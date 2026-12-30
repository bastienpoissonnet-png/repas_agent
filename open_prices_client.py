"""Client API publique Open Food Facts — Open Prices (https://prices.openfoodfacts.org/api/v1).

Récupère les vrais prix relevés par la communauté chez E.Leclerc et Monoprix :
1. Cherche le magasin exact de l'utilisateur via sa ville (osm_address_city__like + osm_name__like).
2. Récupère les prix récents de ce magasin (prioritaires).
3. Complète avec les prix France de l'enseigne si le magasin local a moins de 20 relevés.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx

from database import RepasDB, VALID_STORES, normalize_text

logger = logging.getLogger("open_prices_client")

BASE_URL = "https://prices.openfoodfacts.org/api/v1"
USER_AGENT = "RepasAgent/2.0 (Discord NAS Bot; +https://github.com/bastienpoissonnet-png/repas_agent)"

STORE_SEARCH_NAMES: Dict[str, str] = {
    "leclerc": "Leclerc",
    "monoprix": "Monoprix",
}

_DEPT_KEYWORDS: List[Tuple[str, Tuple[str, ...]]] = [
    ("Boucherie & Volaille", (
        "poulet", "dinde", "boeuf", "steak", "hache", "porc", "jambon",
        "lardon", "saucisse", "merguez", "veau", "agneau", "canard", "escalope",
    )),
    ("Poissonnerie", (
        "saumon", "cabillaud", "colin", "thon", "sardine", "maquereau",
        "crevette", "truite", "poisson", "merlu", "surimi",
    )),
    ("Fruits & Légumes", (
        "courgette", "tomate", "carotte", "poivron", "oignon", "ail", "echalote",
        "brocoli", "epinard", "salade", "laitue", "pomme", "banane", "poire",
        "citron", "avocat", "champignon", "haricot vert", "poireau", "chou",
        "aubergine", "concombre", "pomme de terre", "patate",
    )),
    ("Crèmerie & Fromages", (
        "oeuf", "lait", "beurre", "creme", "yaourt", "fromage", "mozzarella",
        "emmental", "comte", "chevre", "feta", "parmesan", "gruyere", "ricotta",
        "camembert", "skyr", "mascarpone", "flan",
    )),
    ("Surgelés", ("surgele", "congele", "glace")),
    ("Épicerie salée", (
        "pate", "penne", "spaghetti", "coquillette", "riz", "lentille", "pois chiche",
        "haricot", "sauce", "coulis", "pesto", "conserve", "huile", "vinaigre",
        "sel", "poivre", "epice", "curry", "paprika", "farine", "semoule", "quinoa",
        "boulgour", "moutarde", "soupe", "bouillon", "coco", "tortilla", "pain",
    )),
]


def infer_department(name: str) -> str:
    """Déduit le rayon probable d'un produit à partir de son libellé (mots entiers)."""
    norm = normalize_text(name)
    for dept, keywords in _DEPT_KEYWORDS:
        for kw in keywords:
            if re.search(rf"\b{re.escape(kw)}(?:s|es)?\b", norm):
                return dept
    return "Autres"


def _extract_product_name(raw_item: Dict[str, Any]) -> str:
    product = raw_item.get("product") or {}
    name = (
        product.get("product_name")
        or raw_item.get("product_name")
        or ""
    ).strip()
    if name:
        return name

    category_tag = (raw_item.get("category_tag") or "").strip()
    if category_tag:
        cleaned = re.sub(r"^[a-z]{2}:", "", category_tag)
        cleaned = cleaned.replace("-", " ").strip()
        if cleaned:
            return cleaned.capitalize()
    return ""


def _extract_quantity(raw_item: Dict[str, Any]) -> str:
    product = raw_item.get("product") or {}
    qty = product.get("product_quantity") or raw_item.get("product_quantity")
    unit = (product.get("product_quantity_unit") or raw_item.get("product_quantity_unit") or "").strip()
    if qty not in (None, "", 0):
        qty_str = str(qty).rstrip("0").rstrip(".") if "." in str(qty) else str(qty)
        return f"{qty_str}{unit}".strip()
    price_per = (raw_item.get("price_per") or "").strip()
    if price_per:
        return f"au {price_per.lower()}"
    return ""


def _parse_price_entry(raw_item: Dict[str, Any], store: str) -> Optional[Dict[str, Any]]:
    try:
        price_val = raw_item.get("price")
        if price_val is None:
            return None
        price = float(price_val)
        if price <= 0:
            return None
    except (ValueError, TypeError):
        return None

    name = _extract_product_name(raw_item)
    if not name or len(name) < 2:
        return None

    observed_at = str(raw_item.get("date") or "")[:10] or None
    is_discount = bool(raw_item.get("price_is_discounted"))
    promo_details = "Promo relevée" if is_discount else ""

    return {
        "display_name": name,
        "store": store,
        "price": round(price, 2),
        "unit_quantity": _extract_quantity(raw_item),
        "department": infer_department(name),
        "source": "open_prices",
        "promo_details": promo_details,
        "observed_at": observed_at,
        "expires_at": None,
    }


class OpenPricesClient:
    """Client HTTP vers l'API Open Food Facts Open Prices."""

    def __init__(
        self,
        timeout: float = 15.0,
        client: Optional[httpx.Client] = None,
    ):
        self.timeout = timeout
        self._external_client = client
        self.headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }

    def _get_json(self, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{BASE_URL}{path}"
        if self._external_client is not None:
            resp = self._external_client.get(url, params=params, headers=self.headers)
            resp.raise_for_status()
            return resp.json()

        with httpx.Client(headers=self.headers, timeout=self.timeout, follow_redirects=True) as client:
            resp = client.get(url, params=params)
            resp.raise_for_status()
            return resp.json()

    def find_location(self, store: str, city: str) -> Optional[Dict[str, Any]]:
        """Recherche le magasin Open Prices le plus actif dans une ville donnée."""
        chain = STORE_SEARCH_NAMES.get(store)
        if not chain or not city or not city.strip():
            return None

        params = {
            "osm_name__like": chain,
            "osm_address_city__like": city.strip(),
            "osm_address_country__like": "France",
            "order_by": "-price_count",
            "size": 10,
        }
        data = self._get_json("/locations", params)
        items = data.get("items") or []
        if not items:
            return None

        best = items[0]
        return {
            "id": int(best["id"]),
            "osm_name": best.get("osm_name") or chain,
            "osm_address_city": best.get("osm_address_city") or city.strip(),
            "price_count": int(best.get("price_count") or 0),
        }

    def fetch_store_prices(
        self,
        store: str,
        location_id: Optional[int] = None,
        city: Optional[str] = None,
        max_items: int = 100,
    ) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Récupère les prix récents d'un magasin (local prioritaire + repli enseigne France)."""
        chain = STORE_SEARCH_NAMES.get(store)
        if not chain:
            raise ValueError(f"Enseigne non supportée : {store!r}")

        resolved_location: Optional[Dict[str, Any]] = None
        if not location_id and city:
            resolved_location = self.find_location(store, city)
            if resolved_location:
                location_id = resolved_location["id"]

        deduped: Dict[str, Dict[str, Any]] = {}
        local_count = 0

        if location_id:
            data_local = self._get_json(
                "/prices",
                {
                    "location_id": location_id,
                    "currency": "EUR",
                    "order_by": "-date",
                    "size": max_items,
                },
            )
            for raw in data_local.get("items") or []:
                parsed = _parse_price_entry(raw, store)
                if not parsed:
                    continue
                key = normalize_text(parsed["display_name"])
                if not key:
                    continue
                existing = deduped.get(key)
                if existing is None or (parsed["observed_at"] or "") > (existing["observed_at"] or ""):
                    deduped[key] = parsed
            local_count = len(deduped)

        if local_count < 20:
            data_chain = self._get_json(
                "/prices",
                {
                    "location__osm_name__like": chain,
                    "currency": "EUR",
                    "order_by": "-date",
                    "size": max_items,
                },
            )
            for raw in data_chain.get("items") or []:
                parsed = _parse_price_entry(raw, store)
                if not parsed:
                    continue
                key = normalize_text(parsed["display_name"])
                if not key or key in deduped:
                    # Les prix locaux du magasin exact restent prioritaires
                    continue
                deduped[key] = parsed

        return list(deduped.values()), resolved_location

    def sync_all_stores(self, db: RepasDB, max_items_per_store: int = 100) -> Dict[str, Any]:
        """Synchronise E.Leclerc et Monoprix dans SQLite sans lever d'exception fatale."""
        purged = db.purge_expired_promos()
        targets = db.get_store_sync_targets()
        summary: Dict[str, Any] = {
            "synced": {},
            "locations": {},
            "purged_promos": purged,
            "errors": [],
        }

        for store in VALID_STORES:
            owner_channel_id, city, raw_loc_id = targets.get(store, (db.default_channel_id, "", ""))
            city = city.strip()
            raw_loc_id = raw_loc_id.strip()
            loc_id = int(raw_loc_id) if raw_loc_id.isdigit() else None

            try:
                items, resolved = self.fetch_store_prices(
                    store=store,
                    location_id=loc_id,
                    city=city or None,
                    max_items=max_items_per_store,
                )
                if resolved and resolved.get("id"):
                    db.set_profile_field(
                        f"{store}_location_id",
                        str(resolved["id"]),
                        channel_id=owner_channel_id,
                    )
                    summary["locations"][store] = resolved
                elif loc_id:
                    summary["locations"][store] = {"id": loc_id, "osm_address_city": city}

                count = db.upsert_prices_bulk(items)
                summary["synced"][store] = count
                logger.info("Open Prices : %d prix synchronisés pour %s", count, store)
            except Exception as exc:
                msg = f"{store}: {exc}"
                logger.warning("Échec synchro Open Prices (%s)", msg)
                summary["synced"][store] = 0
                summary["errors"].append(msg)

        return summary
