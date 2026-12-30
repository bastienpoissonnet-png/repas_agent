"""Base de données SQLite persistante pour MealOps V2 (multi-salons / multi-profils).

Architecture :
- prices : PARTAGÉE entre tous les salons (tickets, promos, open_prices communs)
- meal_history : CLOISONNÉE par channel_id (historique et favoris propres à chaque personne)
- profile : CLOISONNÉ par channel_id (budget, matériel, mode de repas, objectifs nutritionnels)
- pantry : CLOISONNÉ par channel_id (placard permanent propre à chaque personne)

Inclut une migration automatique idempotente et sans perte depuis le schéma mono-salon.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

VALID_STORES: Tuple[str, ...] = ("leclerc", "monoprix")
STORE_LABELS: Dict[str, str] = {
    "leclerc": "E.Leclerc",
    "monoprix": "Monoprix",
}
SOURCE_PRIORITY: Dict[str, int] = {
    "promo": 0,
    "ticket": 1,
    "open_prices": 2,
}
VALID_SOURCES: Set[str] = set(SOURCE_PRIORITY.keys())

_STOPWORDS: Set[str] = {
    "de", "du", "des", "la", "le", "les", "l", "d", "au", "aux",
    "en", "a", "et", "bio", "frais", "fraiche", "fraiches", "nature",
    "x2", "x4", "x6", "x10", "x12", "g", "kg", "ml", "cl", "l",
}

DEFAULT_PANTRY_ITEMS: List[Tuple[str, str]] = [
    ("Riz basmati", "Féculents"),
    ("Pâtes", "Féculents"),
    ("Sel", "Épices & Condiments"),
    ("Poivre", "Épices & Condiments"),
    ("Huile de cuisson", "Épices & Condiments"),
]

FANNY_PANTRY_ITEMS: List[Tuple[str, str]] = [
    ("Riz basmati", "Féculents"),
    ("Quinoa / Sarrasin", "Féculents"),
    ("Sel", "Épices & Condiments"),
    ("Poivre", "Épices & Condiments"),
    ("Huile d'olive", "Épices & Condiments"),
]

FANNY_DIETARY_GOALS = (
    "Limiter le gluten (privilégier riz, quinoa, pommes de terre, sarrasin, pâtes sans gluten) ; "
    "riche en fer (lentilles, épinards, œufs, bœuf maigre, pois chiches, associer une source de vitamine C "
    "comme poivron, tomate ou citron pour l'absorption) ; "
    "déficit calorique (repas rassasiants, riches en protéines et légumes, légers en matières grasses, "
    "estimer les kcal par portion)"
)


def _resolve_default_db_path() -> str:
    env_path = os.getenv("DB_PATH")
    if env_path:
        return env_path
    if Path("/app/data").exists():
        return "/app/data/repas.db"
    return str(Path(__file__).resolve().parent / "data" / "repas.db")


DEFAULT_DB_PATH = _resolve_default_db_path()


def normalize_text(text: str) -> str:
    """Normalise une chaîne (NFKD ASCII, minuscules, espaces simples)."""
    if not text:
        return ""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ASCII", "ignore").decode("utf-8")
    ascii_text = re.sub(r"[^a-z0-9\s]+", " ", ascii_text.lower())
    return re.sub(r"\s+", " ", ascii_text).strip()


def _tokenize(text: str) -> Set[str]:
    """Découpe un libellé en mots-clés significatifs (sans mots vides FR)."""
    norm = normalize_text(text)
    tokens: Set[str] = set()
    for tok in norm.split():
        if tok in _STOPWORDS or len(tok) <= 1 or tok.isdigit():
            continue
        if len(tok) > 4 and tok.endswith("s") and not tok.endswith("is"):
            tokens.add(tok[:-1])
        else:
            tokens.add(tok)
    return tokens


def _today_iso() -> str:
    return date.today().isoformat()


def _default_profile_values(preset: str = "default") -> Dict[str, str]:
    base = {
        "owner_name": "Bastien",
        "meal_mode": "tupperware_x2",
        "dietary_goals": "",
        "google_tasks_enabled": "true",
        "equipment": "1 poêle, 1 casserole, micro-ondes",
        "max_prep_min": "15",
        "max_cost_per_portion": "4.0",
        "dislikes": "",
        "preferences": "",
        "leclerc_city": os.getenv("LECLERC_CITY", "").strip(),
        "leclerc_location_id": "",
        "monoprix_city": os.getenv("MONOPRIX_CITY", "").strip(),
        "monoprix_location_id": "",
        "default_store": "auto",
        "weekly_reminder_enabled": "true",
        "weekly_reminder_hour": "19",
    }
    if preset == "fanny":
        base.update(
            {
                "owner_name": "Fanny",
                "meal_mode": "dinner_only",
                "max_cost_per_portion": "5.0",
                "dietary_goals": FANNY_DIETARY_GOALS,
                "google_tasks_enabled": "false",
            }
        )
    return base


def _normalize_store(store: str) -> str:
    s = normalize_text(store)
    if "leclerc" in s:
        return "leclerc"
    if "monoprix" in s or "monop" in s:
        return "monoprix"
    raise ValueError(f"Magasin non supporté : {store!r} (attendu: 'leclerc' ou 'monoprix')")


def _table_columns(conn: sqlite3.Connection, table_name: str) -> Set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r["name"]) for r in rows}


class RepasDB:
    """Gestionnaire SQLite thread-safe multi-salons pour MealOps V2."""

    def __init__(self, db_path: Optional[str] = None, default_channel_id: str = "default"):
        self.db_path = db_path or _resolve_default_db_path()
        self.default_channel_id = str(default_channel_id or "default")
        self._is_memory = self.db_path == ":memory:"
        self._lock = threading.RLock()
        self._memory_conn: Optional[sqlite3.Connection] = None

        if not self._is_memory:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        else:
            self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._memory_conn.row_factory = sqlite3.Row

        self._init_schema()

    def _cid(self, channel_id: Optional[str]) -> str:
        return str(channel_id) if channel_id is not None and str(channel_id).strip() else self.default_channel_id

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._is_memory and self._memory_conn is not None:
                try:
                    yield self._memory_conn
                    self._memory_conn.commit()
                except Exception:
                    self._memory_conn.rollback()
                    raise
            else:
                conn = sqlite3.connect(self.db_path, timeout=15.0)
                conn.row_factory = sqlite3.Row
                try:
                    conn.execute("PRAGMA journal_mode=WAL;")
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            # 1. Table prices (partagée entre tous les salons)
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS prices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_key TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    store TEXT NOT NULL,
                    price REAL NOT NULL,
                    unit_quantity TEXT DEFAULT '',
                    department TEXT DEFAULT 'Épicerie salée',
                    source TEXT NOT NULL,
                    promo_details TEXT DEFAULT '',
                    observed_at TEXT NOT NULL,
                    expires_at TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(product_key, store, source)
                );

                CREATE INDEX IF NOT EXISTS idx_prices_store_key
                    ON prices (store, product_key);
                CREATE INDEX IF NOT EXISTS idx_prices_expires
                    ON prices (expires_at);
                """
            )

            # 2. Migration idempotente de profile
            profile_cols = _table_columns(conn, "profile")
            if not profile_cols:
                conn.execute(
                    """
                    CREATE TABLE profile (
                        channel_id TEXT NOT NULL,
                        key TEXT NOT NULL,
                        value TEXT NOT NULL,
                        PRIMARY KEY (channel_id, key)
                    )
                    """
                )
            elif "channel_id" not in profile_cols:
                conn.execute("ALTER TABLE profile RENAME TO profile_legacy")
                conn.execute(
                    """
                    CREATE TABLE profile (
                        channel_id TEXT NOT NULL,
                        key TEXT NOT NULL,
                        value TEXT NOT NULL,
                        PRIMARY KEY (channel_id, key)
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO profile (channel_id, key, value) SELECT ?, key, value FROM profile_legacy",
                    (self.default_channel_id,),
                )
                conn.execute("DROP TABLE profile_legacy")

            # 3. Migration idempotente de pantry
            pantry_cols = _table_columns(conn, "pantry")
            if not pantry_cols:
                conn.execute(
                    """
                    CREATE TABLE pantry (
                        channel_id TEXT NOT NULL,
                        item_key TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        category TEXT DEFAULT 'Placard',
                        PRIMARY KEY (channel_id, item_key)
                    )
                    """
                )
            elif "channel_id" not in pantry_cols:
                conn.execute("ALTER TABLE pantry RENAME TO pantry_legacy")
                conn.execute(
                    """
                    CREATE TABLE pantry (
                        channel_id TEXT NOT NULL,
                        item_key TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        category TEXT DEFAULT 'Placard',
                        PRIMARY KEY (channel_id, item_key)
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO pantry (channel_id, item_key, display_name, category) "
                    "SELECT ?, item_key, display_name, category FROM pantry_legacy",
                    (self.default_channel_id,),
                )
                conn.execute("DROP TABLE pantry_legacy")

            # 4. Migration idempotente de meal_history
            history_cols = _table_columns(conn, "meal_history")
            if not history_cols:
                conn.execute(
                    """
                    CREATE TABLE meal_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        channel_id TEXT NOT NULL DEFAULT 'default',
                        dish_title TEXT NOT NULL,
                        normalized_title TEXT NOT NULL,
                        cooked_date TEXT NOT NULL,
                        day_label TEXT DEFAULT '',
                        cost_per_portion REAL DEFAULT 0.0,
                        is_favorite INTEGER DEFAULT 0,
                        ingredients_json TEXT DEFAULT '[]',
                        steps_json TEXT DEFAULT '[]',
                        created_at TEXT NOT NULL
                    )
                    """
                )
            elif "channel_id" not in history_cols:
                conn.execute(
                    "ALTER TABLE meal_history ADD COLUMN channel_id TEXT NOT NULL DEFAULT 'default'"
                )
                if self.default_channel_id != "default":
                    conn.execute(
                        "UPDATE meal_history SET channel_id = ? WHERE channel_id = 'default'",
                        (self.default_channel_id,),
                    )

            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_meal_history_channel_date "
                "ON meal_history (channel_id, cooked_date DESC)"
            )

        self.ensure_channel_initialized(self.default_channel_id, preset="default")

    def ensure_channel_initialized(self, channel_id: str, preset: str = "default") -> None:
        """Initialise profil et placard d'un salon sans jamais écraser les valeurs existantes."""
        cid = self._cid(channel_id)
        defaults = _default_profile_values(preset=preset)
        pantry_seed = FANNY_PANTRY_ITEMS if preset == "fanny" else DEFAULT_PANTRY_ITEMS

        with self._connect() as conn:
            for key, val in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO profile (channel_id, key, value) VALUES (?, ?, ?)",
                    (cid, key, str(val)),
                )

            seeded = conn.execute(
                "SELECT value FROM profile WHERE channel_id = ? AND key = 'pantry_seeded'",
                (cid,),
            ).fetchone()
            if not seeded:
                for display_name, category in pantry_seed:
                    conn.execute(
                        "INSERT OR IGNORE INTO pantry (channel_id, item_key, display_name, category) "
                        "VALUES (?, ?, ?, ?)",
                        (cid, normalize_text(display_name), display_name, category),
                    )
                conn.execute(
                    "INSERT OR REPLACE INTO profile (channel_id, key, value) VALUES (?, 'pantry_seeded', '1')",
                    (cid,),
                )

    # =================================================================
    # Prix (partagés entre tous les salons)
    # =================================================================

    def upsert_price(
        self,
        display_name: str,
        store: str,
        price: float,
        source: str,
        unit_quantity: str = "",
        department: str = "Épicerie salée",
        promo_details: str = "",
        observed_at: Optional[str] = None,
        expires_at: Optional[str] = None,
    ) -> None:
        norm_store = _normalize_store(store)
        if source not in VALID_SOURCES:
            raise ValueError(f"Source de prix invalide : {source!r}")
        if price is None or float(price) <= 0:
            raise ValueError(f"Prix invalide : {price!r}")

        clean_name = display_name.strip()
        product_key = normalize_text(clean_name)
        if not product_key:
            raise ValueError("Nom de produit vide")

        obs = observed_at or _today_iso()
        now_iso = datetime.now().isoformat(timespec="seconds")

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO prices (
                    product_key, display_name, store, price, unit_quantity,
                    department, source, promo_details, observed_at, expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_key, store, source) DO UPDATE SET
                    display_name = excluded.display_name,
                    price = excluded.price,
                    unit_quantity = CASE WHEN excluded.unit_quantity != '' THEN excluded.unit_quantity ELSE prices.unit_quantity END,
                    department = excluded.department,
                    promo_details = excluded.promo_details,
                    observed_at = excluded.observed_at,
                    expires_at = excluded.expires_at,
                    created_at = excluded.created_at
                """,
                (
                    product_key,
                    clean_name,
                    norm_store,
                    round(float(price), 2),
                    (unit_quantity or "").strip(),
                    (department or "Épicerie salée").strip(),
                    source,
                    (promo_details or "").strip(),
                    obs,
                    expires_at,
                    now_iso,
                ),
            )

    def upsert_prices_bulk(self, items: List[Dict[str, Any]]) -> int:
        count = 0
        for item in items:
            try:
                price_val = float(item.get("price") or 0.0)
                if price_val <= 0:
                    continue
                self.upsert_price(
                    display_name=item["display_name"],
                    store=item["store"],
                    price=price_val,
                    source=item["source"],
                    unit_quantity=item.get("unit_quantity", ""),
                    department=item.get("department", "Épicerie salée"),
                    promo_details=item.get("promo_details", ""),
                    observed_at=item.get("observed_at"),
                    expires_at=item.get("expires_at"),
                )
                count += 1
            except (KeyError, ValueError, TypeError):
                continue
        return count

    def purge_expired_promos(self, today: Optional[str] = None) -> int:
        cutoff = today or _today_iso()
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM prices WHERE expires_at IS NOT NULL AND expires_at < ?",
                (cutoff,),
            )
            return cur.rowcount

    def delete_price(self, query: str, store: Optional[str] = None) -> int:
        """Supprime un produit par correspondance exacte (ou unique par sous-chaîne)."""
        q_norm = normalize_text(query)
        if not q_norm:
            return 0
        norm_store = _normalize_store(store) if store else None

        with self._connect() as conn:
            if norm_store:
                cur = conn.execute(
                    "DELETE FROM prices WHERE product_key = ? AND store = ?",
                    (q_norm, norm_store),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM prices WHERE product_key = ?",
                    (q_norm,),
                )
            if cur.rowcount > 0:
                return cur.rowcount

            if norm_store:
                rows = conn.execute(
                    "SELECT DISTINCT product_key FROM prices WHERE store = ? AND product_key LIKE ?",
                    (norm_store, f"%{q_norm}%"),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT DISTINCT product_key FROM prices WHERE product_key LIKE ?",
                    (f"%{q_norm}%",),
                ).fetchall()

            if len(rows) != 1:
                return 0

            matched_key = rows[0]["product_key"]
            if norm_store:
                cur = conn.execute(
                    "DELETE FROM prices WHERE product_key = ? AND store = ?",
                    (matched_key, norm_store),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM prices WHERE product_key = ?",
                    (matched_key,),
                )
            return cur.rowcount

    def find_best_price(
        self,
        query: str,
        store: str,
        today: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        norm_store = _normalize_store(store)
        query_norm = normalize_text(query)
        query_tokens = _tokenize(query)
        if not query_norm:
            return None

        cutoff = today or _today_iso()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM prices
                WHERE store = ?
                  AND (expires_at IS NULL OR expires_at >= ?)
                """,
                (norm_store, cutoff),
            ).fetchall()

        best_row: Optional[Dict[str, Any]] = None
        best_rank: Optional[Tuple[int, float, str]] = None

        for r in rows:
            pk = r["product_key"]
            row_tokens = _tokenize(r["display_name"])

            score = 0.0
            if pk == query_norm:
                score = 1.0
            elif query_norm in pk or (len(pk) >= 4 and pk in query_norm):
                shorter = min(len(query_norm), len(pk))
                longer = max(len(query_norm), len(pk))
                score = 0.75 + 0.2 * (shorter / longer)
            elif query_tokens and row_tokens:
                overlap = query_tokens & row_tokens
                if overlap:
                    precision = len(overlap) / len(row_tokens)
                    recall = len(overlap) / len(query_tokens)
                    if recall >= 0.5 or len(overlap) >= 2:
                        score = 0.5 * recall + 0.3 * precision

            if score < 0.45:
                continue

            src_prio = SOURCE_PRIORITY.get(r["source"], 9)
            obs = r["observed_at"] or ""
            rank = (src_prio, -round(score, 4), obs)
            if best_rank is None:
                best_rank = rank
                best_row = dict(r)
            elif (rank[0], rank[1]) < (best_rank[0], best_rank[1]) or (
                (rank[0], rank[1]) == (best_rank[0], best_rank[1]) and rank[2] > best_rank[2]
            ):
                best_rank = rank
                best_row = dict(r)

        return best_row

    def get_active_promos(
        self,
        store: Optional[str] = None,
        today: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        cutoff = today or _today_iso()
        with self._connect() as conn:
            if store:
                norm_store = _normalize_store(store)
                rows = conn.execute(
                    """
                    SELECT * FROM prices
                    WHERE source = 'promo'
                      AND store = ?
                      AND (expires_at IS NULL OR expires_at >= ?)
                    ORDER BY observed_at DESC, display_name ASC
                    """,
                    (norm_store, cutoff),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM prices
                    WHERE source = 'promo'
                      AND (expires_at IS NULL OR expires_at >= ?)
                    ORDER BY store ASC, observed_at DESC, display_name ASC
                    """,
                    (cutoff,),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_known_prices_summary(
        self,
        store: Optional[str] = None,
        limit: int = 60,
        today: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        cutoff = today or _today_iso()
        with self._connect() as conn:
            if store:
                norm_store = _normalize_store(store)
                rows = conn.execute(
                    """
                    SELECT * FROM prices
                    WHERE store = ?
                      AND (expires_at IS NULL OR expires_at >= ?)
                    ORDER BY CASE source WHEN 'promo' THEN 0 WHEN 'ticket' THEN 1 ELSE 2 END,
                             observed_at DESC
                    LIMIT ?
                    """,
                    (norm_store, cutoff, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM prices
                    WHERE (expires_at IS NULL OR expires_at >= ?)
                    ORDER BY CASE source WHEN 'promo' THEN 0 WHEN 'ticket' THEN 1 ELSE 2 END,
                             observed_at DESC
                    LIMIT ?
                    """,
                    (cutoff, limit),
                ).fetchall()
        return [dict(r) for r in rows]

    def search_prices(
        self,
        query: str,
        store: Optional[str] = None,
        today: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        q_norm = normalize_text(query)
        q_tokens = _tokenize(query)
        cutoff = today or _today_iso()
        with self._connect() as conn:
            if store:
                norm_store = _normalize_store(store)
                rows = conn.execute(
                    """
                    SELECT * FROM prices
                    WHERE store = ?
                      AND (expires_at IS NULL OR expires_at >= ?)
                    ORDER BY CASE source WHEN 'promo' THEN 0 WHEN 'ticket' THEN 1 ELSE 2 END,
                             observed_at DESC
                    """,
                    (norm_store, cutoff),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM prices
                    WHERE (expires_at IS NULL OR expires_at >= ?)
                    ORDER BY store ASC,
                             CASE source WHEN 'promo' THEN 0 WHEN 'ticket' THEN 1 ELSE 2 END,
                             observed_at DESC
                    """,
                    (cutoff,),
                ).fetchall()

        matches: List[Dict[str, Any]] = []
        for r in rows:
            pk = r["product_key"]
            if q_norm and q_norm in pk:
                matches.append(dict(r))
            elif q_tokens and (q_tokens & _tokenize(r["display_name"])):
                matches.append(dict(r))
        return matches

    def get_price_stats(self, today: Optional[str] = None) -> Dict[str, Any]:
        cutoff = today or _today_iso()
        stats: Dict[str, Any] = {
            "total": 0,
            "by_store": {s: {"total": 0, "promo": 0, "ticket": 0, "open_prices": 0} for s in VALID_STORES},
        }
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT store, source, COUNT(*) as cnt
                FROM prices
                WHERE (expires_at IS NULL OR expires_at >= ?)
                GROUP BY store, source
                """,
                (cutoff,),
            ).fetchall()

        for r in rows:
            s = r["store"]
            src = r["source"]
            cnt = int(r["cnt"])
            stats["total"] += cnt
            if s in stats["by_store"]:
                stats["by_store"][s]["total"] += cnt
                if src in stats["by_store"][s]:
                    stats["by_store"][s][src] += cnt
        return stats

    def get_store_sync_targets(self) -> Dict[str, Tuple[str, str, str]]:
        """Retourne (channel_id, city, location_id) pour chaque enseigne afin de synchroniser Open Prices."""
        targets: Dict[str, Tuple[str, str, str]] = {}
        with self._connect() as conn:
            for store in VALID_STORES:
                city_key = f"{store}_city"
                loc_key = f"{store}_location_id"
                rows = conn.execute(
                    """
                    SELECT channel_id, key, value
                    FROM profile
                    WHERE key IN (?, ?)
                    ORDER BY CASE WHEN channel_id = ? THEN 0 ELSE 1 END, channel_id ASC
                    """,
                    (city_key, loc_key, self.default_channel_id),
                ).fetchall()

                by_ch: Dict[str, Dict[str, str]] = {}
                for r in rows:
                    by_ch.setdefault(r["channel_id"], {})[r["key"]] = r["value"]

                chosen = (self.default_channel_id, "", "")
                for ch_id, vals in by_ch.items():
                    city = (vals.get(city_key) or "").strip()
                    loc_id = (vals.get(loc_key) or "").strip()
                    if city or loc_id:
                        chosen = (ch_id, city, loc_id)
                        break
                targets[store] = chosen
        return targets

    # =================================================================
    # Historique des repas & favoris (cloisonné par salon)
    # =================================================================

    def add_meal_history(
        self,
        dish_title: str,
        day_label: str = "",
        cost_per_portion: float = 0.0,
        ingredients: Optional[List[str]] = None,
        steps: Optional[List[str]] = None,
        is_favorite: bool = False,
        cooked_date: Optional[str] = None,
        channel_id: Optional[str] = None,
    ) -> int:
        cid = self._cid(channel_id)
        clean_title = dish_title.strip()
        norm_title = normalize_text(clean_title)
        c_date = cooked_date or _today_iso()
        now_iso = datetime.now().isoformat(timespec="seconds")

        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO meal_history (
                    channel_id, dish_title, normalized_title, cooked_date, day_label,
                    cost_per_portion, is_favorite, ingredients_json, steps_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    clean_title,
                    norm_title,
                    c_date,
                    day_label,
                    round(float(cost_per_portion or 0.0), 2),
                    1 if is_favorite else 0,
                    json.dumps(ingredients or [], ensure_ascii=False),
                    json.dumps(steps or [], ensure_ascii=False),
                    now_iso,
                ),
            )
            return int(cur.lastrowid)

    def get_recent_meals(
        self,
        days: int = 21,
        limit: int = 15,
        channel_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        cid = self._cid(channel_id)
        cutoff = (date.today() - timedelta(days=days)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM meal_history
                WHERE channel_id = ? AND cooked_date >= ?
                ORDER BY cooked_date DESC, id DESC
                LIMIT ?
                """,
                (cid, cutoff, limit),
            ).fetchall()
        result: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["is_favorite"] = bool(d["is_favorite"])
            d["ingredients"] = json.loads(d.pop("ingredients_json", "[]") or "[]")
            d["steps"] = json.loads(d.pop("steps_json", "[]") or "[]")
            result.append(d)
        return result

    def get_favorite_meals(
        self,
        limit: int = 15,
        channel_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        cid = self._cid(channel_id)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM meal_history
                WHERE channel_id = ? AND is_favorite = 1
                ORDER BY cooked_date DESC, id DESC
                LIMIT ?
                """,
                (cid, limit),
            ).fetchall()
        seen: Set[str] = set()
        result: List[Dict[str, Any]] = []
        for r in rows:
            if r["normalized_title"] in seen:
                continue
            seen.add(r["normalized_title"])
            d = dict(r)
            d["is_favorite"] = True
            d["ingredients"] = json.loads(d.pop("ingredients_json", "[]") or "[]")
            d["steps"] = json.loads(d.pop("steps_json", "[]") or "[]")
            result.append(d)
        return result

    def toggle_favorite(self, dish_title: str, channel_id: Optional[str] = None) -> bool:
        cid = self._cid(channel_id)
        norm_title = normalize_text(dish_title)
        if not norm_title:
            return False
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, is_favorite FROM meal_history
                WHERE channel_id = ? AND normalized_title = ?
                ORDER BY id DESC LIMIT 1
                """,
                (cid, norm_title),
            ).fetchone()
            if row is not None:
                new_val = 0 if row["is_favorite"] else 1
                conn.execute(
                    "UPDATE meal_history SET is_favorite = ? WHERE id = ?",
                    (new_val, row["id"]),
                )
                return bool(new_val)
        self.add_meal_history(dish_title=dish_title, is_favorite=True, channel_id=cid)
        return True

    # =================================================================
    # Profil utilisateur (cloisonné par salon)
    # =================================================================

    def get_profile(self, channel_id: Optional[str] = None) -> Dict[str, str]:
        cid = self._cid(channel_id)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM profile WHERE channel_id = ?",
                (cid,),
            ).fetchall()
        profile = {r["key"]: r["value"] for r in rows}
        profile.pop("pantry_seeded", None)
        return profile

    def set_profile_field(
        self,
        key: str,
        value: str,
        channel_id: Optional[str] = None,
    ) -> None:
        cid = self._cid(channel_id)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO profile (channel_id, key, value)
                VALUES (?, ?, ?)
                ON CONFLICT(channel_id, key) DO UPDATE SET value = excluded.value
                """,
                (cid, key.strip(), str(value).strip()),
            )

    # =================================================================
    # Placard configurable (cloisonné par salon)
    # =================================================================

    def get_pantry(self, channel_id: Optional[str] = None) -> List[Dict[str, str]]:
        cid = self._cid(channel_id)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT item_key, display_name, category FROM pantry "
                "WHERE channel_id = ? ORDER BY category ASC, display_name ASC",
                (cid,),
            ).fetchall()
        return [dict(r) for r in rows]

    def add_pantry_item(
        self,
        display_name: str,
        category: str = "Placard",
        channel_id: Optional[str] = None,
    ) -> None:
        cid = self._cid(channel_id)
        clean = display_name.strip()
        key = normalize_text(clean)
        if not key:
            raise ValueError("Nom d'article vide")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO pantry (channel_id, item_key, display_name, category)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(channel_id, item_key) DO UPDATE SET
                    display_name = excluded.display_name,
                    category = excluded.category
                """,
                (cid, key, clean, (category or "Placard").strip()),
            )

    def remove_pantry_item(self, name: str, channel_id: Optional[str] = None) -> bool:
        cid = self._cid(channel_id)
        key = normalize_text(name)
        if not key:
            return False
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM pantry WHERE channel_id = ? AND item_key = ?",
                (cid, key),
            )
            if cur.rowcount > 0:
                return True
            rows = conn.execute(
                "SELECT item_key FROM pantry WHERE channel_id = ?",
                (cid,),
            ).fetchall()
            for r in rows:
                if key in r["item_key"]:
                    conn.execute(
                        "DELETE FROM pantry WHERE channel_id = ? AND item_key = ?",
                        (cid, r["item_key"]),
                    )
                    return True
        return False
