"""Structured database layer supporting SQLite (default) and Supabase."""

from __future__ import annotations

import json
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
import uuid
from abc import ABC, abstractmethod
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from config import AppConfig


class DatabaseConfigError(RuntimeError):
    """Raised when the configured database is offline or missing credentials."""


class ValidationError(ValueError):
    """Raised when user-supplied payload fails validation."""


class NotFoundError(LookupError):
    """Raised when a requested record does not exist."""


def now_local() -> datetime:
    return datetime.now().astimezone().replace(microsecond=0)


def parse_iso_local(value: str) -> datetime:
    """Parse an ISO timestamp string and normalize to local timezone."""
    raw = (value or "").strip()
    if not raw:
        return now_local()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError(f"Invalid timestamp format: {value}") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=now_local().tzinfo)
    return dt.astimezone(now_local().tzinfo)


def _validate_cake_payload(data: dict[str, Any], partial: bool = False) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}

    if not partial or "name" in data:
        name = str(data.get("name", "")).strip()
        if not name:
            raise ValidationError("Cake name is required.")
        if len(name) > 80:
            raise ValidationError("Cake name must be 80 characters or fewer.")
        cleaned["name"] = name

    if not partial or "category" in data:
        category = str(data.get("category", "Cakes")).strip() or "Cakes"
        cleaned["category"] = category[:40]

    if not partial or "selling_price" in data:
        try:
            selling_price = float(data["selling_price"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationError("Selling price must be a valid number.") from exc
        if selling_price <= 0:
            raise ValidationError("Selling price must be greater than 0.")
        cleaned["selling_price"] = round(selling_price, 2)

    if not partial or "cost_price" in data:
        try:
            cost_price = float(data["cost_price"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationError("Cost price must be a valid number.") from exc
        if cost_price < 0:
            raise ValidationError("Cost price cannot be negative.")
        cleaned["cost_price"] = round(cost_price, 2)

    if not partial or "stock_qty" in data:
        try:
            stock_qty = int(data.get("stock_qty", 0))
        except (TypeError, ValueError) as exc:
            raise ValidationError("Stock quantity must be a whole number.") from exc
        if stock_qty < 0:
            raise ValidationError("Stock quantity cannot be negative.")
        cleaned["stock_qty"] = stock_qty

    if not partial or "is_available" in data:
        val = data.get("is_available", True)
        if isinstance(val, str):
            val = val.strip().lower() in ("1", "true", "yes", "on")
        cleaned["is_available"] = bool(val)

    if not partial or "description" in data:
        cleaned["description"] = str(data.get("description", "")).strip()[:400]

    if not partial or "image_url" in data:
        cleaned["image_url"] = str(data.get("image_url", "")).strip()[:1000]

    return cleaned


class DatabaseAdapter(ABC):
    """Abstract repository interface for cakes, sales, settings, and image storage."""

    provider_name: str = "base"

    @abstractmethod
    def check_health(self) -> dict[str, Any]:
        pass

    @abstractmethod
    def ensure_initialized_and_seeded(self) -> None:
        pass

    @abstractmethod
    def list_cakes(self) -> list[dict[str, Any]]:
        pass

    @abstractmethod
    def get_cake(self, cake_id: str) -> dict[str, Any]:
        pass

    @abstractmethod
    def create_cake(self, payload: dict[str, Any]) -> dict[str, Any]:
        pass

    @abstractmethod
    def update_cake(self, cake_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        pass

    @abstractmethod
    def delete_cake(self, cake_id: str) -> None:
        pass

    @abstractmethod
    def list_sales(self, since_iso: str | None = None) -> list[dict[str, Any]]:
        pass

    @abstractmethod
    def create_sale(
        self,
        cake_id: str,
        quantity: int,
        unit_price: float | None = None,
        sold_at: str | None = None,
    ) -> dict[str, Any]:
        pass

    @abstractmethod
    def delete_sale(self, sale_id: str) -> dict[str, Any]:
        pass

    @abstractmethod
    def get_settings(self) -> dict[str, str]:
        pass

    @abstractmethod
    def update_settings(self, updates: dict[str, Any]) -> dict[str, str]:
        pass

    @abstractmethod
    def save_image(self, filename: str, content: bytes, content_type: str) -> str:
        pass


class SQLiteAdapter(DatabaseAdapter):
    provider_name = "sqlite"

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.db_path = config.database_path
        self.storage_dir = config.local_storage_dir

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def check_health(self) -> dict[str, Any]:
        try:
            with self._connect() as conn:
                conn.execute("SELECT 1").fetchone()
            return {
                "ok": True,
                "provider": "sqlite",
                "configured": True,
                "storage": "local_disk",
                "database": str(self.db_path.name),
            }
        except Exception as exc:
            raise DatabaseConfigError(f"SQLite unavailable: {exc}") from exc

    def ensure_initialized_and_seeded(self) -> None:
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cakes (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'Cakes',
                    selling_price REAL NOT NULL,
                    cost_price REAL NOT NULL,
                    stock_qty INTEGER NOT NULL DEFAULT 0,
                    is_available INTEGER NOT NULL DEFAULT 1,
                    description TEXT NOT NULL DEFAULT '',
                    image_url TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sales (
                    id TEXT PRIMARY KEY,
                    cake_id TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    unit_price REAL NOT NULL,
                    unit_cost REAL NOT NULL,
                    sold_at TEXT NOT NULL,
                    FOREIGN KEY (cake_id) REFERENCES cakes(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_sales_sold_at ON sales(sold_at);
                CREATE INDEX IF NOT EXISTS idx_sales_cake_id ON sales(cake_id);

                CREATE TABLE IF NOT EXISTS shop_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            defaults = {
                "shop_name": "Crumb & Cream",
                "currency": self.config.default_currency,
                "low_stock_threshold": str(self.config.low_stock_threshold),
                "daily_target_revenue": "8500",
                "language": "en",
                "theme": "light",
            }
            for k, v in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO shop_settings (key, value) VALUES (?, ?)",
                    (k, v),
                )

    @staticmethod
    def _row_to_cake(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "category": row["category"],
            "selling_price": round(float(row["selling_price"]), 2),
            "cost_price": round(float(row["cost_price"]), 2),
            "stock_qty": int(row["stock_qty"]),
            "is_available": bool(row["is_available"]),
            "description": row["description"] or "",
            "image_url": row["image_url"] or "",
            "created_at": row["created_at"],
        }

    def list_cakes(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM cakes ORDER BY created_at DESC, name ASC").fetchall()
        return [self._row_to_cake(r) for r in rows]

    def get_cake(self, cake_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM cakes WHERE id = ?", (cake_id,)).fetchone()
        if not row:
            raise NotFoundError("Cake item not found.")
        return self._row_to_cake(row)

    def create_cake(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = _validate_cake_payload(payload, partial=False)
        cake = {
            "id": str(uuid.uuid4()),
            **data,
            "created_at": now_local().isoformat(),
        }
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cakes (id, name, category, selling_price, cost_price, stock_qty, is_available, description, image_url, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cake["id"],
                    cake["name"],
                    cake["category"],
                    cake["selling_price"],
                    cake["cost_price"],
                    cake["stock_qty"],
                    1 if cake["is_available"] else 0,
                    cake["description"],
                    cake["image_url"],
                    cake["created_at"],
                ),
            )
        return cake

    def update_cake(self, cake_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        existing = self.get_cake(cake_id)
        updates = _validate_cake_payload(payload, partial=True)
        merged = {**existing, **updates}
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE cakes
                SET name = ?, category = ?, selling_price = ?, cost_price = ?, stock_qty = ?,
                    is_available = ?, description = ?, image_url = ?
                WHERE id = ?
                """,
                (
                    merged["name"],
                    merged["category"],
                    merged["selling_price"],
                    merged["cost_price"],
                    merged["stock_qty"],
                    1 if merged["is_available"] else 0,
                    merged["description"],
                    merged["image_url"],
                    cake_id,
                ),
            )
        return merged

    def delete_cake(self, cake_id: str) -> None:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM cakes WHERE id = ?", (cake_id,))
        if cur.rowcount == 0:
            raise NotFoundError("Cake item not found.")

    def list_sales(self, since_iso: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if since_iso:
                rows = conn.execute(
                    "SELECT * FROM sales WHERE sold_at >= ? ORDER BY sold_at DESC",
                    (since_iso,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM sales ORDER BY sold_at DESC").fetchall()
        return [
            {
                "id": r["id"],
                "cake_id": r["cake_id"],
                "quantity": int(r["quantity"]),
                "unit_price": round(float(r["unit_price"]), 2),
                "unit_cost": round(float(r["unit_cost"]), 2),
                "sold_at": r["sold_at"],
            }
            for r in rows
        ]

    def create_sale(
        self,
        cake_id: str,
        quantity: int,
        unit_price: float | None = None,
        sold_at: str | None = None,
    ) -> dict[str, Any]:
        if quantity <= 0:
            raise ValidationError("Sale quantity must be at least 1.")
        cake = self.get_cake(cake_id)
        resolved_price = round(float(unit_price), 2) if unit_price is not None else cake["selling_price"]
        if resolved_price < 0:
            raise ValidationError("Sale unit price cannot be negative.")
        resolved_cost = cake["cost_price"]
        resolved_time = parse_iso_local(sold_at).isoformat() if sold_at else now_local().isoformat()

        sale = {
            "id": str(uuid.uuid4()),
            "cake_id": cake_id,
            "quantity": int(quantity),
            "unit_price": resolved_price,
            "unit_cost": resolved_cost,
            "sold_at": resolved_time,
        }
        new_stock = max(0, cake["stock_qty"] - int(quantity))
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO sales (id, cake_id, quantity, unit_price, unit_cost, sold_at) VALUES (?, ?, ?, ?, ?, ?)",
                (sale["id"], sale["cake_id"], sale["quantity"], sale["unit_price"], sale["unit_cost"], sale["sold_at"]),
            )
            conn.execute(
                "UPDATE cakes SET stock_qty = ? WHERE id = ?",
                (new_stock, cake_id),
            )
        return sale

    def delete_sale(self, sale_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM sales WHERE id = ?", (sale_id,)).fetchone()
            if not row:
                raise NotFoundError("Sale entry not found.")
            conn.execute("DELETE FROM sales WHERE id = ?", (sale_id,))
            conn.execute(
                "UPDATE cakes SET stock_qty = stock_qty + ? WHERE id = ?",
                (int(row["quantity"]), row["cake_id"]),
            )
        return {
            "id": row["id"],
            "cake_id": row["cake_id"],
            "quantity": int(row["quantity"]),
        }

    def get_settings(self) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM shop_settings").fetchall()
        return {r["key"]: r["value"] for r in rows}

    def update_settings(self, updates: dict[str, Any]) -> dict[str, str]:
        allowed = {"shop_name", "currency", "low_stock_threshold", "daily_target_revenue", "language", "theme"}
        with self._connect() as conn:
            for k, v in updates.items():
                if k in allowed:
                    val_str = str(v).strip()
                    if k == "language" and val_str not in ("en", "mr"):
                        raise ValidationError("Language must be 'en' or 'mr'.")
                    if k == "theme" and val_str not in ("light", "dark"):
                        raise ValidationError("Theme must be 'light' or 'dark'.")
                    if k == "low_stock_threshold":
                        if not val_str.isdigit() or int(val_str) < 1:
                            raise ValidationError("Low stock threshold must be a whole number >= 1.")
                    if k == "daily_target_revenue":
                        try:
                            if float(val_str) < 0:
                                raise ValueError
                        except ValueError as exc:
                            raise ValidationError("Daily target revenue must be >= 0.") from exc
                    conn.execute(
                        "INSERT INTO shop_settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (k, val_str),
                    )
        return self.get_settings()

    def save_image(self, filename: str, content: bytes, content_type: str) -> str:
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        ext = Path(filename).suffix.lower()
        if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}:
            ext = ".png"
        unique_name = f"{uuid.uuid4().hex}{ext}"
        target = self.storage_dir / unique_name
        target.write_bytes(content)
        return f"/storage/cakes/{unique_name}"


class SupabaseAdapter(DatabaseAdapter):
    """REST + Storage adapter for Supabase (PostgREST + Supabase Storage)."""

    provider_name = "supabase"

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def _require_config(self) -> None:
        if not self.config.is_supabase_configured:
            raise DatabaseConfigError(
                "Supabase is selected (DB_PROVIDER=supabase) but SUPABASE_URL or SUPABASE_KEY is not configured in .env."
            )

    def _request(
        self,
        method: str,
        path: str,
        body: Any = None,
        extra_headers: dict[str, str] | None = None,
        raw_bytes: bytes | None = None,
    ) -> Any:
        self._require_config()
        url = f"{self.config.supabase_url}{path}"
        headers = {
            "apikey": self.config.supabase_key,
            "Authorization": f"Bearer {self.config.supabase_key}",
            "Accept": "application/json",
        }
        data: bytes | None = None
        if raw_bytes is not None:
            data = raw_bytes
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read()
                if not raw:
                    return None
                ctype = resp.headers.get("Content-Type", "")
                if "application/json" in ctype or raw.startswith((b"[", b"{")):
                    return json.loads(raw.decode("utf-8"))
                return raw.decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")
            if exc.code in (401, 403):
                raise DatabaseConfigError(f"Supabase auth error ({exc.code}): check your API keys.") from exc
            if exc.code == 404:
                raise NotFoundError("Requested record or Supabase table not found.") from exc
            raise DatabaseConfigError(f"Supabase error ({exc.code}): {err_body[:200]}") from exc
        except urllib.error.URLError as exc:
            raise DatabaseConfigError(f"Cannot reach Supabase (offline or invalid URL): {exc.reason}") from exc

    def check_health(self) -> dict[str, Any]:
        self._require_config()
        self._request("GET", "/rest/v1/cakes?select=id&limit=1")
        return {
            "ok": True,
            "provider": "supabase",
            "configured": True,
            "storage": "supabase_storage",
            "database": self.config.supabase_url,
        }

    def ensure_initialized_and_seeded(self) -> None:
        self._require_config()

    @staticmethod
    def _normalize_cake(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "name": str(row["name"]),
            "category": str(row.get("category", "Cakes")),
            "selling_price": round(float(row["selling_price"]), 2),
            "cost_price": round(float(row["cost_price"]), 2),
            "stock_qty": int(row.get("stock_qty", 0)),
            "is_available": bool(row.get("is_available", True)),
            "description": str(row.get("description") or ""),
            "image_url": str(row.get("image_url") or ""),
            "created_at": str(row.get("created_at") or now_local().isoformat()),
        }

    def list_cakes(self) -> list[dict[str, Any]]:
        rows = self._request("GET", "/rest/v1/cakes?select=*&order=created_at.desc,name.asc") or []
        return [self._normalize_cake(r) for r in rows]

    def get_cake(self, cake_id: str) -> dict[str, Any]:
        q = urllib.parse.quote(cake_id, safe="")
        rows = self._request("GET", f"/rest/v1/cakes?id=eq.{q}&select=*") or []
        if not rows:
            raise NotFoundError("Cake item not found.")
        return self._normalize_cake(rows[0])

    def create_cake(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = _validate_cake_payload(payload, partial=False)
        cake = {"id": str(uuid.uuid4()), **data, "created_at": now_local().isoformat()}
        rows = self._request(
            "POST",
            "/rest/v1/cakes",
            body=cake,
            extra_headers={"Prefer": "return=representation"},
        )
        return self._normalize_cake(rows[0])

    def update_cake(self, cake_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        updates = _validate_cake_payload(payload, partial=True)
        q = urllib.parse.quote(cake_id, safe="")
        rows = self._request(
            "PATCH",
            f"/rest/v1/cakes?id=eq.{q}",
            body=updates,
            extra_headers={"Prefer": "return=representation"},
        )
        if not rows:
            raise NotFoundError("Cake item not found.")
        return self._normalize_cake(rows[0])

    def delete_cake(self, cake_id: str) -> None:
        q = urllib.parse.quote(cake_id, safe="")
        rows = self._request(
            "DELETE",
            f"/rest/v1/cakes?id=eq.{q}",
            extra_headers={"Prefer": "return=representation"},
        )
        if not rows:
            raise NotFoundError("Cake item not found.")

    def list_sales(self, since_iso: str | None = None) -> list[dict[str, Any]]:
        path = "/rest/v1/sales?select=*&order=sold_at.desc"
        if since_iso:
            q = urllib.parse.quote(since_iso, safe="")
            path += f"&sold_at=gte.{q}"
        rows = self._request("GET", path) or []
        return [
            {
                "id": str(r["id"]),
                "cake_id": str(r["cake_id"]),
                "quantity": int(r["quantity"]),
                "unit_price": round(float(r["unit_price"]), 2),
                "unit_cost": round(float(r["unit_cost"]), 2),
                "sold_at": str(r["sold_at"]),
            }
            for r in rows
        ]

    def create_sale(
        self,
        cake_id: str,
        quantity: int,
        unit_price: float | None = None,
        sold_at: str | None = None,
    ) -> dict[str, Any]:
        if quantity <= 0:
            raise ValidationError("Sale quantity must be at least 1.")
        cake = self.get_cake(cake_id)
        resolved_price = round(float(unit_price), 2) if unit_price is not None else cake["selling_price"]
        if resolved_price < 0:
            raise ValidationError("Sale unit price cannot be negative.")
        sale = {
            "id": str(uuid.uuid4()),
            "cake_id": cake_id,
            "quantity": int(quantity),
            "unit_price": resolved_price,
            "unit_cost": cake["cost_price"],
            "sold_at": parse_iso_local(sold_at).isoformat() if sold_at else now_local().isoformat(),
        }
        rows = self._request(
            "POST",
            "/rest/v1/sales",
            body=sale,
            extra_headers={"Prefer": "return=representation"},
        )
        new_stock = max(0, cake["stock_qty"] - int(quantity))
        self.update_cake(cake_id, {"stock_qty": new_stock})
        return rows[0]

    def delete_sale(self, sale_id: str) -> dict[str, Any]:
        q = urllib.parse.quote(sale_id, safe="")
        rows = self._request(
            "DELETE",
            f"/rest/v1/sales?id=eq.{q}",
            extra_headers={"Prefer": "return=representation"},
        )
        if not rows:
            raise NotFoundError("Sale entry not found.")
        row = rows[0]
        try:
            cake = self.get_cake(str(row["cake_id"]))
            self.update_cake(cake["id"], {"stock_qty": cake["stock_qty"] + int(row["quantity"])})
        except NotFoundError:
            pass
        return {"id": str(row["id"]), "cake_id": str(row["cake_id"]), "quantity": int(row["quantity"])}

    def get_settings(self) -> dict[str, str]:
        try:
            rows = self._request("GET", "/rest/v1/shop_settings?select=*") or []
            base = {
                "shop_name": "Crumb & Cream",
                "currency": self.config.default_currency,
                "low_stock_threshold": str(self.config.low_stock_threshold),
                "daily_target_revenue": "8500",
                "language": "en",
                "theme": "light",
            }
            for r in rows:
                base[str(r["key"])] = str(r["value"])
            return base
        except Exception:
            return {
                "shop_name": "Crumb & Cream",
                "currency": self.config.default_currency,
                "low_stock_threshold": str(self.config.low_stock_threshold),
                "daily_target_revenue": "8500",
                "language": "en",
                "theme": "light",
            }

    def update_settings(self, updates: dict[str, Any]) -> dict[str, str]:
        allowed = {"shop_name", "currency", "low_stock_threshold", "daily_target_revenue", "language", "theme"}
        rows = [{"key": k, "value": str(v).strip()} for k, v in updates.items() if k in allowed]
        if rows:
            self._request(
                "POST",
                "/rest/v1/shop_settings",
                body=rows,
                extra_headers={"Prefer": "resolution=merge-duplicates"},
            )
        return self.get_settings()

    def save_image(self, filename: str, content: bytes, content_type: str) -> str:
        self._require_config()
        ext = Path(filename).suffix.lower() or ".png"
        object_path = f"cakes/{uuid.uuid4().hex}{ext}"
        bucket = self.config.supabase_storage_bucket
        self._request(
            "POST",
            f"/storage/v1/object/{bucket}/{object_path}",
            raw_bytes=content,
            extra_headers={"Content-Type": content_type or "image/png", "x-upsert": "true"},
        )
        return f"{self.config.supabase_url}/storage/v1/object/public/{bucket}/{object_path}"


def create_database_adapter(config: AppConfig) -> DatabaseAdapter:
    if config.db_provider == "supabase":
        return SupabaseAdapter(config)
    return SQLiteAdapter(config)


def compute_dashboard_payload(
    cakes: list[dict[str, Any]],
    sales: list[dict[str, Any]],
    settings: dict[str, str],
    period: str = "daily",
) -> dict[str, Any]:
    """Compute today's summary, smart recommendations, and period analytics."""
    now = now_local()
    today_date = now.date()
    low_stock_threshold = int(settings.get("low_stock_threshold", "4") or "4")

    cake_map = {c["id"]: c for c in cakes}
    enriched_sales: list[dict[str, Any]] = []
    for s in sales:
        dt = parse_iso_local(s["sold_at"])
        cake = cake_map.get(s["cake_id"])
        rev = round(s["quantity"] * s["unit_price"], 2)
        cost = round(s["quantity"] * s["unit_cost"], 2)
        profit = round(rev - cost, 2)
        enriched_sales.append(
            {
                **s,
                "_dt": dt,
                "cake_name": cake["name"] if cake else "Removed Item",
                "cake_category": cake["category"] if cake else "Other",
                "cake_image_url": cake["image_url"] if cake else "",
                "revenue": rev,
                "cost": cost,
                "profit": profit,
            }
        )

    def summarize(subset: list[dict[str, Any]]) -> dict[str, Any]:
        rev = round(sum(x["revenue"] for x in subset), 2)
        cost = round(sum(x["cost"] for x in subset), 2)
        profit = round(rev - cost, 2)
        units = sum(x["quantity"] for x in subset)
        margin = round((profit / rev) * 100, 1) if rev > 0 else 0.0

        by_cake: dict[str, dict[str, Any]] = {}
        for x in subset:
            cid = x["cake_id"]
            if cid not in by_cake:
                c_obj = cake_map.get(cid, {})
                by_cake[cid] = {
                    "cake_id": cid,
                    "name": x["cake_name"],
                    "category": x["cake_category"],
                    "image_url": x["cake_image_url"],
                    "units_sold": 0,
                    "revenue": 0.0,
                    "cost": 0.0,
                    "profit": 0.0,
                    "stock_qty": c_obj.get("stock_qty", 0),
                }
            row = by_cake[cid]
            row["units_sold"] += x["quantity"]
            row["revenue"] = round(row["revenue"] + x["revenue"], 2)
            row["cost"] = round(row["cost"] + x["cost"], 2)
            row["profit"] = round(row["profit"] + x["profit"], 2)

        comparison = sorted(by_cake.values(), key=lambda r: (r["revenue"], r["units_sold"]), reverse=True)
        for row in comparison:
            row["margin_pct"] = round((row["profit"] / row["revenue"]) * 100, 1) if row["revenue"] > 0 else 0.0

        top_selling = max(comparison, key=lambda r: (r["units_sold"], r["revenue"]), default=None)
        highest_profit = max(comparison, key=lambda r: (r["profit"], r["units_sold"]), default=None)
        return {
            "revenue": rev,
            "cost": cost,
            "net_profit": profit,
            "margin_pct": margin,
            "units_sold": units,
            "order_count": len(subset),
            "top_selling_cake": top_selling,
            "highest_profit_cake": highest_profit,
            "cake_comparison": comparison,
        }

    today_sales = [x for x in enriched_sales if x["_dt"].date() == today_date]
    week_start = today_date - timedelta(days=6)
    month_start = today_date - timedelta(days=29)
    week_sales = [x for x in enriched_sales if x["_dt"].date() >= week_start]
    month_sales = [x for x in enriched_sales if x["_dt"].date() >= month_start]

    today_stats = summarize(today_sales)

    if period == "weekly":
        period_sales = week_sales
    elif period == "monthly":
        period_sales = month_sales
    else:
        period = "daily"
        period_sales = today_sales

    period_stats = summarize(period_sales)

    # Trend series for the selected period
    trend: list[dict[str, Any]] = []
    if period == "daily":
        by_hour = defaultdict(lambda: {"revenue": 0.0, "cost": 0.0, "profit": 0.0, "units": 0})
        for x in today_sales:
            h = x["_dt"].hour
            by_hour[h]["revenue"] += x["revenue"]
            by_hour[h]["cost"] += x["cost"]
            by_hour[h]["profit"] += x["profit"]
            by_hour[h]["units"] += x["quantity"]
        for h in range(8, 22):
            ampm = "AM" if h < 12 else "PM"
            h12 = h if 1 <= h <= 12 else (h - 12 if h > 12 else 12)
            bucket = by_hour[h]
            trend.append(
                {
                    "label": f"{h12}{ampm}",
                    "date_key": f"{h:02d}:00",
                    "revenue": round(bucket["revenue"], 2),
                    "cost": round(bucket["cost"], 2),
                    "profit": round(bucket["profit"], 2),
                    "units": bucket["units"],
                }
            )
    elif period == "weekly":
        by_day = defaultdict(lambda: {"revenue": 0.0, "cost": 0.0, "profit": 0.0, "units": 0})
        for x in week_sales:
            d = x["_dt"].date()
            by_day[d]["revenue"] += x["revenue"]
            by_day[d]["cost"] += x["cost"]
            by_day[d]["profit"] += x["profit"]
            by_day[d]["units"] += x["quantity"]
        for offset in range(6, -1, -1):
            d = today_date - timedelta(days=offset)
            bucket = by_day[d]
            trend.append(
                {
                    "label": "Today" if offset == 0 else d.strftime("%a"),
                    "date_key": d.isoformat(),
                    "revenue": round(bucket["revenue"], 2),
                    "cost": round(bucket["cost"], 2),
                    "profit": round(bucket["profit"], 2),
                    "units": bucket["units"],
                }
            )
    else:
        by_day = defaultdict(lambda: {"revenue": 0.0, "cost": 0.0, "profit": 0.0, "units": 0})
        for x in month_sales:
            d = x["_dt"].date()
            by_day[d]["revenue"] += x["revenue"]
            by_day[d]["cost"] += x["cost"]
            by_day[d]["profit"] += x["profit"]
            by_day[d]["units"] += x["quantity"]
        for offset in range(29, -1, -1):
            d = today_date - timedelta(days=offset)
            bucket = by_day[d]
            trend.append(
                {
                    "label": d.strftime("%d %b"),
                    "date_key": d.isoformat(),
                    "revenue": round(bucket["revenue"], 2),
                    "cost": round(bucket["cost"], 2),
                    "profit": round(bucket["profit"], 2),
                    "units": bucket["units"],
                }
            )

    # Peak hour distribution (based on selected period, or fallback to week if today has few)
    hour_source = period_sales if period_sales else week_sales
    hour_buckets = defaultdict(lambda: {"revenue": 0.0, "profit": 0.0, "units": 0, "orders": 0})
    for x in hour_source:
        h = x["_dt"].hour
        hour_buckets[h]["revenue"] += x["revenue"]
        hour_buckets[h]["profit"] += x["profit"]
        hour_buckets[h]["units"] += x["quantity"]
        hour_buckets[h]["orders"] += 1

    max_hour_units = max((v["units"] for v in hour_buckets.values()), default=0)
    peak_hours: list[dict[str, Any]] = []
    for h in range(8, 22):
        ampm = "a" if h < 12 else "p"
        h12 = h if 1 <= h <= 12 else (h - 12 if h > 12 else 12)
        b = hour_buckets[h]
        peak_hours.append(
            {
                "hour": h,
                "label": f"{h12}{ampm}",
                "revenue": round(b["revenue"], 2),
                "profit": round(b["profit"], 2),
                "units": b["units"],
                "orders": b["orders"],
                "is_peak": max_hour_units > 0 and b["units"] >= max_hour_units * 0.78,
            }
        )

    # Smart recommendations engine
    recommendations: list[dict[str, Any]] = []
    low_stock_cakes = sorted(
        [c for c in cakes if c["is_available"] and c["stock_qty"] <= low_stock_threshold],
        key=lambda c: c["stock_qty"],
    )

    if low_stock_cakes:
        urgent = [c for c in low_stock_cakes if c["stock_qty"] == 0]
        if urgent:
            names = ", ".join(c["name"] for c in urgent[:2])
            recommendations.append(
                {
                    "type": "stock_alert",
                    "severity": "urgent",
                    "title": f"Out of stock: {names}",
                    "detail": "Queue a fresh batch immediately or pause menu visibility until baked.",
                    "cake_id": urgent[0]["id"],
                    "meta": {"out_of_stock": True, "names": names},
                }
            )
        else:
            top_low = low_stock_cakes[0]
            recommendations.append(
                {
                    "type": "stock_alert",
                    "severity": "warning",
                    "title": f"Low tray alert: {top_low['name']} ({top_low['stock_qty']} left)",
                    "detail": f"Below your {low_stock_threshold}-unit threshold. Prep a fresh batch soon.",
                    "cake_id": top_low["id"],
                    "meta": {
                        "out_of_stock": False,
                        "name": top_low["name"],
                        "stock_qty": top_low["stock_qty"],
                        "threshold": low_stock_threshold,
                    },
                }
            )

    # High-margin & fast-moving recommendation
    week_stats = summarize(week_sales)
    week_units_by_cake = {r["cake_id"]: r["units_sold"] for r in week_stats["cake_comparison"]}
    high_margin_winners = []
    for c in cakes:
        if not c["is_available"] or c["selling_price"] <= 0:
            continue
        margin_pct = ((c["selling_price"] - c["cost_price"]) / c["selling_price"]) * 100
        sold_7d = week_units_by_cake.get(c["id"], 0)
        if margin_pct >= 50 and sold_7d >= 3:
            high_margin_winners.append((sold_7d * margin_pct, c, round(margin_pct, 1), sold_7d))

    if high_margin_winners:
        high_margin_winners.sort(key=lambda t: t[0], reverse=True)
        _, winner, m_pct, sold_7d = high_margin_winners[0]
        recommendations.append(
            {
                "type": "bake_more",
                "severity": "positive",
                "title": f"Bake more {winner['name']}",
                "detail": f"Strong {m_pct}% margin with {sold_7d} sold this week—prioritize extra prep before rush hour.",
                "cake_id": winner["id"],
                "meta": {"name": winner["name"], "margin_pct": m_pct, "sold_7d": sold_7d},
            }
        )

    # Low-margin or negative-margin flag
    low_margin_items = []
    for c in cakes:
        if c["selling_price"] > 0:
            m_pct = ((c["selling_price"] - c["cost_price"]) / c["selling_price"]) * 100
            if m_pct < 30:
                low_margin_items.append((m_pct, c))
    if low_margin_items:
        low_margin_items.sort(key=lambda t: t[0])
        m_pct, item = low_margin_items[0]
        recommendations.append(
            {
                "type": "margin_alert",
                "severity": "warning",
                "title": f"Thin margin on {item['name']} ({round(m_pct, 1)}%)",
                "detail": "Ingredient cost eats most of the price. Consider adjusting price or trimming portion cost.",
                "cake_id": item["id"],
                "meta": {"name": item["name"], "margin_pct": round(m_pct, 1)},
            }
        )

    # Slow-moving item flag
    slow_movers = []
    for c in cakes:
        if c["is_available"]:
            sold_7d = week_units_by_cake.get(c["id"], 0)
            if sold_7d <= 2:
                slow_movers.append((sold_7d, c))
    if slow_movers:
        slow_movers.sort(key=lambda t: t[0])
        sold_7d, slow = slow_movers[0]
        recommendations.append(
            {
                "type": "slow_mover",
                "severity": "info",
                "title": f"Slow mover: {slow['name']} ({sold_7d} sold / 7d)",
                "detail": "Try pairing with coffee as an afternoon combo or bake smaller batches to cut waste.",
                "cake_id": slow["id"],
                "meta": {"name": slow["name"], "sold_7d": sold_7d},
            }
        )

    # Peak hour insight
    if peak_hours:
        best_hour = max(peak_hours, key=lambda b: (b["units"], b["revenue"]))
        if best_hour["units"] > 0:
            h = best_hour["hour"]
            next_h = (h + 1) % 24
            def fmt_hr(hr: int) -> str:
                ap = "AM" if hr < 12 else "PM"
                h12 = hr if 1 <= hr <= 12 else (hr - 12 if hr > 12 else 12)
                return f"{h12}:00 {ap}"
            recommendations.append(
                {
                    "type": "peak_hours",
                    "severity": "info",
                    "title": f"Peak rush: {fmt_hr(h)} – {fmt_hr(next_h)}",
                    "detail": f"{best_hour['units']} units moved in your busiest hour. Have fresh counter trays ready 30 mins early.",
                    "meta": {"start": fmt_hr(h), "end": fmt_hr(next_h), "units": best_hour["units"]},
                }
            )

    clean_sales = [
        {k: v for k, v in x.items() if k != "_dt"}
        for x in period_sales
    ]

    return {
        "period": period,
        "today_summary": {
            **today_stats,
            "low_stock_cakes": low_stock_cakes,
        },
        "recommendations": recommendations,
        "analytics": {
            "summary": period_stats,
            "trend": trend,
            "peak_hours": peak_hours,
            "cake_comparison": period_stats["cake_comparison"],
            "sales": clean_sales,
        },
    }
