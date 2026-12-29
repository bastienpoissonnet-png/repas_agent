"""Client REST officiel Google Tasks API v1 (compatible comptes @gmail.com personnels).

Utilise un refresh_token OAuth2 (stocké dans .env) et httpx pour :
1. Obtenir un access_token frais via oauth2.googleapis.com/token.
2. Trouver ou créer la liste dédiée (par défaut '🛒 Courses MealOps').
3. Vider les anciennes tâches de la semaine précédente.
4. Ajouter la tâche '🍱 Menu de la semaine' (avec planning + recettes en notes)
   et 1 tâche cochable par article de la liste de courses.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

import httpx

from database import STORE_LABELS
from meal_planner import WeeklyPlan

logger = logging.getLogger("google_tasks_client")

OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
TASKS_BASE_URL = "https://tasks.googleapis.com/tasks/v1"
DEFAULT_LIST_NAME = "🛒 Courses MealOps"
MAX_NOTES_LEN = 8000

_SOURCE_LABELS: Dict[str, str] = {
    "ticket": "🧾 Ticket",
    "promo": "🏷️ Promo",
    "open_prices": "🌐 Open Prices",
    "estimated": "~ Estimé",
}


def _format_menu_notes(plan: WeeklyPlan) -> str:
    store_label = STORE_LABELS.get(plan.selected_store, plan.selected_store)
    lines: List[str] = [
        f"Période : {plan.start_day} -> Vendredi midi",
        f"Magasin : {store_label} (~{plan.total_estimated_price:.2f} €)",
        "",
    ]
    for slot in plan.schedule:
        if slot.is_cooked:
            bal = f" [{slot.balanced_summary}]" if slot.balanced_summary else ""
            lines.append(f"• {slot.day} : {slot.dish_title}{bal}")
            if slot.ingredients:
                lines.append("  Ingrédients : " + ", ".join(slot.ingredients))
            if slot.steps:
                for idx, step in enumerate(slot.steps, start=1):
                    lines.append(f"  {idx}. {step}")
        else:
            lines.append(f"• {slot.day} : {slot.dish_title}")
    text = "\n".join(lines)
    if len(text) > MAX_NOTES_LEN:
        return text[: MAX_NOTES_LEN - 20] + "\n... (tronqué)"
    return text


class GoogleTasksClient:
    """Client léger pour synchroniser le planning validé vers Google Tasks."""

    def __init__(
        self,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        refresh_token: Optional[str] = None,
        list_name: Optional[str] = None,
        timeout: float = 15.0,
        http_client: Optional[httpx.Client] = None,
    ):
        self.client_id = (
            os.getenv("GOOGLE_TASKS_CLIENT_ID", "") if client_id is None else client_id
        ).strip()
        self.client_secret = (
            os.getenv("GOOGLE_TASKS_CLIENT_SECRET", "") if client_secret is None else client_secret
        ).strip()
        self.refresh_token = (
            os.getenv("GOOGLE_TASKS_REFRESH_TOKEN", "") if refresh_token is None else refresh_token
        ).strip()
        self.list_name = (
            os.getenv("GOOGLE_TASKS_LIST_NAME", DEFAULT_LIST_NAME) if list_name is None else list_name
        ).strip() or DEFAULT_LIST_NAME
        self.timeout = timeout
        self._external_client = http_client

    @property
    def is_configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.refresh_token)

    def _get_client(self) -> httpx.Client:
        if self._external_client is not None:
            return self._external_client
        return httpx.Client(timeout=self.timeout, follow_redirects=True)

    def _refresh_access_token(self, client: httpx.Client) -> str:
        resp = client.post(
            OAUTH_TOKEN_URL,
            data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": self.refresh_token,
                "grant_type": "refresh_token",
            },
        )
        resp.raise_for_status()
        token = resp.json().get("access_token")
        if not token:
            raise RuntimeError("Réponse OAuth Google sans access_token.")
        return str(token)

    def _find_or_create_tasklist(self, client: httpx.Client, headers: Dict[str, str]) -> str:
        resp = client.get(f"{TASKS_BASE_URL}/users/@me/lists", headers=headers, params={"maxResults": 100})
        resp.raise_for_status()
        for item in resp.json().get("items") or []:
            if (item.get("title") or "").strip() == self.list_name:
                return str(item["id"])

        create_resp = client.post(
            f"{TASKS_BASE_URL}/users/@me/lists",
            headers=headers,
            json={"title": self.list_name},
        )
        create_resp.raise_for_status()
        return str(create_resp.json()["id"])

    def _clear_tasklist(self, client: httpx.Client, headers: Dict[str, str], tasklist_id: str) -> int:
        resp = client.get(
            f"{TASKS_BASE_URL}/lists/{tasklist_id}/tasks",
            headers=headers,
            params={"showCompleted": "true", "showHidden": "true", "maxResults": 100},
        )
        resp.raise_for_status()
        deleted = 0
        for task in resp.json().get("items") or []:
            task_id = task.get("id")
            if not task_id:
                continue
            del_resp = client.delete(
                f"{TASKS_BASE_URL}/lists/{tasklist_id}/tasks/{task_id}",
                headers=headers,
            )
            if del_resp.status_code in (200, 204):
                deleted += 1
        return deleted

    def sync_plan(self, plan: WeeklyPlan) -> Dict[str, Any]:
        """Remplace la liste Google Tasks dédiée par le menu et les courses du planning validé."""
        if not self.is_configured:
            raise RuntimeError(
                "Google Tasks non configuré (GOOGLE_TASKS_CLIENT_ID / CLIENT_SECRET / REFRESH_TOKEN manquants)."
            )

        own_client = self._external_client is None
        client = self._get_client()
        try:
            access_token = self._refresh_access_token(client)
            headers = {"Authorization": f"Bearer {access_token}"}

            tasklist_id = self._find_or_create_tasklist(client, headers)
            deleted_count = self._clear_tasklist(client, headers, tasklist_id)

            store_label = STORE_LABELS.get(plan.selected_store, plan.selected_store)
            created = 0

            # Google Tasks insère chaque nouvelle tâche en haut de liste :
            # on insère donc les articles en ordre inverse, puis la tâche Menu en dernier.
            for item in reversed(plan.shopping_list):
                price, source, promo = item.price_for(plan.selected_store)
                badge = _SOURCE_LABELS.get(source, "~ Estimé")
                if source == "promo" and promo:
                    badge = f"{badge} {promo}"
                qty = f" ({item.quantity})" if item.quantity else ""
                title = f"{item.name}{qty} — {price:.2f} € [{badge}]"
                notes = f"Rayon : {item.department}\nMagasin : {store_label}"
                r = client.post(
                    f"{TASKS_BASE_URL}/lists/{tasklist_id}/tasks",
                    headers=headers,
                    json={"title": title[:1024], "notes": notes},
                )
                r.raise_for_status()
                created += 1

            menu_title = f"🍱 Menu {plan.start_day} -> Vendredi midi ({store_label} ~{plan.total_estimated_price:.2f} €)"
            r_menu = client.post(
                f"{TASKS_BASE_URL}/lists/{tasklist_id}/tasks",
                headers=headers,
                json={"title": menu_title[:1024], "notes": _format_menu_notes(plan)},
            )
            r_menu.raise_for_status()
            created += 1

            return {
                "tasklist_id": tasklist_id,
                "list_name": self.list_name,
                "deleted_previous": deleted_count,
                "tasks_created": created,
                "store": plan.selected_store,
            }
        finally:
            if own_client:
                client.close()
