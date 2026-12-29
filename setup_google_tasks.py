"""Assistant local (à exécuter 1 seule fois sur ton PC) pour obtenir le refresh_token Google Tasks.

Prérequis dans Google Cloud Console :
1. Active l'API "Google Tasks API" (tasks.googleapis.com) sur ton projet.
2. Écran de consentement OAuth : type Externe -> mode Test -> ajoute ton adresse @gmail.com dans "Utilisateurs tests".
3. Identifiants -> Créer des identifiants -> ID client OAuth -> "Application de bureau" (Desktop app).
4. Lance ce script : python setup_google_tasks.py
"""

from __future__ import annotations

import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Optional

import httpx

SCOPE = "https://www.googleapis.com/auth/tasks"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"


class _OAuthCallbackServer(HTTPServer):
    auth_code: Optional[str] = None
    auth_error: Optional[str] = None


class _CallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        server = self.server  # type: ignore[assignment]
        if "code" in params:
            server.auth_code = params["code"][0]
            body = b"<h1>OK !</h1><p>Tu peux fermer cet onglet et revenir dans ton terminal.</p>"
        else:
            server.auth_error = params.get("error", ["unknown_error"])[0]
            body = f"<h1>Erreur</h1><p>{server.auth_error}</p>".encode("utf-8")

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    print("=== Configuration OAuth2 Google Tasks (1 seule fois) ===")
    client_id = input("GOOGLE_TASKS_CLIENT_ID : ").strip()
    client_secret = input("GOOGLE_TASKS_CLIENT_SECRET : ").strip()
    if not client_id or not client_secret:
        print("Client ID et Client Secret requis.")
        return

    server = _OAuthCallbackServer(("127.0.0.1", 0), _CallbackHandler)
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}"

    params = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",
    })
    url = f"{AUTH_URL}?{params}"

    print("\n1. Ouvre cette URL dans ton navigateur (ou elle va s'ouvrir automatiquement) :\n")
    print(url)
    print("\nEn attente de la validation Google...")
    webbrowser.open(url)

    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    thread.join(timeout=180)
    server.server_close()

    if server.auth_error or not server.auth_code:
        print(f"Échec de l'autorisation : {server.auth_error or 'timeout'}")
        return

    resp = httpx.post(
        TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "code": server.auth_code,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=15.0,
    )
    resp.raise_for_status()
    refresh_token = resp.json().get("refresh_token")
    if not refresh_token:
        print("Aucun refresh_token retourné (vérifie prompt=consent).")
        return

    print("\n=== Ajoute ces 3 lignes dans le fichier .env de ton NAS ===")
    print(f"GOOGLE_TASKS_CLIENT_ID={client_id}")
    print(f"GOOGLE_TASKS_CLIENT_SECRET={client_secret}")
    print(f"GOOGLE_TASKS_REFRESH_TOKEN={refresh_token}")


if __name__ == "__main__":
    main()
