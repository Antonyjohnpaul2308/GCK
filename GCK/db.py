"""Database layer for Gated Community Kitchen.

Supports MongoDB / MongoDB Atlas via PyMongo (with Certifi TLS verification)
and provides a seamless PyMongo-compatible local fallback when no MongoDB
instance is reachable, ensuring all 15 collections operate consistently.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

import certifi
from pymongo import MongoClient
from pymongo.errors import PyMongoError
from werkzeug.security import generate_password_hash

logger = logging.getLogger("gck.db")

COLLECTIONS: List[str] = [
    "users",
    "customers",
    "chefs",
    "delivery_partners",
    "food_items",
    "food_inventory",
    "orders",
    "cart",
    "payments",
    "reviews",
    "notifications",
    "food_waste_records",
    "promotions",
    "marketing_campaigns",
    "marketing_analytics",
    "conversations",
    "chat_messages",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _matches_filter(doc: Dict[str, Any], filt: Optional[Dict[str, Any]]) -> bool:
    """Evaluate basic MongoDB query filters against a document."""
    if not filt:
        return True
    for key, expected in filt.items():
        if key == "$or":
            if not any(_matches_filter(doc, sub) for sub in expected):
                return False
            continue
        actual = doc.get(key)
        if isinstance(expected, dict):
            for op, val in expected.items():
                if op == "$in" and actual not in val:
                    return False
                elif op == "$ne" and actual == val:
                    return False
                elif op == "$gt" and not (actual is not None and actual > val):
                    return False
                elif op == "$gte" and not (actual is not None and actual >= val):
                    return False
                elif op == "$lt" and not (actual is not None and actual < val):
                    return False
                elif op == "$lte" and not (actual is not None and actual <= val):
                    return False
        elif actual != expected:
            return False
    return True


def _apply_projection(doc: Dict[str, Any], projection: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out = copy.deepcopy(doc)
    if not projection:
        return out
    includes = {k for k, v in projection.items() if v}
    excludes = {k for k, v in projection.items() if not v}
    if includes:
        out = {k: v for k, v in out.items() if k in includes}
    for k in excludes:
        out.pop(k, None)
    return out


class _InsertOneResult:
    def __init__(self, inserted_id: Any) -> None:
        self.inserted_id = inserted_id


class _UpdateResult:
    def __init__(self, matched_count: int, modified_count: int) -> None:
        self.matched_count = matched_count
        self.modified_count = modified_count


class _DeleteResult:
    def __init__(self, deleted_count: int) -> None:
        self.deleted_count = deleted_count


class LocalCursor:
    """Minimal PyMongo-compatible cursor supporting sort, limit, and iteration."""

    def __init__(self, docs: List[Dict[str, Any]]) -> None:
        self._docs = docs

    def sort(self, key_or_list: Any, direction: int = 1) -> "LocalCursor":
        if isinstance(key_or_list, list):
            for k, d in reversed(key_or_list):
                self._docs.sort(key=lambda item: (item.get(k) is None, item.get(k)), reverse=(d < 0))
        else:
            self._docs.sort(
                key=lambda item: (item.get(key_or_list) is None, item.get(key_or_list)),
                reverse=(direction < 0),
            )
        return self

    def limit(self, count: int) -> "LocalCursor":
        self._docs = self._docs[:count]
        return self

    def __iter__(self) -> Iterable[Dict[str, Any]]:
        return iter(self._docs)


class LocalCollection:
    """Thread-safe in-memory collection backed by an optional JSON file."""

    def __init__(self, name: str, store: "LocalDatabase") -> None:
        self.name = name
        self._store = store

    def _rows(self) -> List[Dict[str, Any]]:
        return self._store._data.setdefault(self.name, [])

    def create_index(self, *args: Any, **kwargs: Any) -> str:
        return f"idx_{self.name}"

    def count_documents(self, filt: Optional[Dict[str, Any]] = None) -> int:
        with self._store._lock:
            return sum(1 for d in self._rows() if _matches_filter(d, filt))

    def find(
        self,
        filt: Optional[Dict[str, Any]] = None,
        projection: Optional[Dict[str, Any]] = None,
    ) -> LocalCursor:
        with self._store._lock:
            matched = [
                _apply_projection(d, projection)
                for d in self._rows()
                if _matches_filter(d, filt)
            ]
            return LocalCursor(matched)

    def find_one(
        self,
        filt: Optional[Dict[str, Any]] = None,
        projection: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._store._lock:
            for d in self._rows():
                if _matches_filter(d, filt):
                    return _apply_projection(d, projection)
            return None

    def insert_one(self, doc: Dict[str, Any]) -> _InsertOneResult:
        with self._store._lock:
            item = copy.deepcopy(doc)
            item.setdefault("_id", uuid.uuid4().hex)
            self._rows().append(item)
            self._store._persist()
            return _InsertOneResult(item["_id"])

    def insert_many(self, docs: List[Dict[str, Any]]) -> None:
        with self._store._lock:
            for doc in docs:
                item = copy.deepcopy(doc)
                item.setdefault("_id", uuid.uuid4().hex)
                self._rows().append(item)
            self._store._persist()

    def update_one(
        self,
        filt: Dict[str, Any],
        update: Dict[str, Any],
        upsert: bool = False,
    ) -> _UpdateResult:
        with self._store._lock:
            rows = self._rows()
            for idx, doc in enumerate(rows):
                if _matches_filter(doc, filt):
                    self._apply_update(rows[idx], update)
                    self._store._persist()
                    return _UpdateResult(1, 1)
            if upsert:
                new_doc = copy.deepcopy(filt)
                new_doc.setdefault("_id", uuid.uuid4().hex)
                self._apply_update(new_doc, update)
                rows.append(new_doc)
                self._store._persist()
                return _UpdateResult(0, 1)
            return _UpdateResult(0, 0)

    def _apply_update(self, doc: Dict[str, Any], update: Dict[str, Any]) -> None:
        if "$set" in update:
            for k, v in update["$set"].items():
                doc[k] = copy.deepcopy(v)
        if "$inc" in update:
            for k, v in update["$inc"].items():
                doc[k] = (doc.get(k) or 0) + v
        if "$push" in update:
            for k, v in update["$push"].items():
                doc.setdefault(k, []).append(copy.deepcopy(v))

    def delete_one(self, filt: Dict[str, Any]) -> _DeleteResult:
        with self._store._lock:
            rows = self._rows()
            for idx, doc in enumerate(rows):
                if _matches_filter(doc, filt):
                    del rows[idx]
                    self._store._persist()
                    return _DeleteResult(1)
            return _DeleteResult(0)

    def delete_many(self, filt: Optional[Dict[str, Any]] = None) -> _DeleteResult:
        with self._store._lock:
            rows = self._rows()
            before = len(rows)
            self._store._data[self.name] = [
                d for d in rows if not _matches_filter(d, filt)
            ]
            deleted = before - len(self._store._data[self.name])
            if deleted:
                self._store._persist()
            return _DeleteResult(deleted)


class LocalDatabase:
    """In-memory / JSON-file database providing access to all 15 collections."""

    def __init__(self, json_path: Optional[str] = None) -> None:
        self._lock = threading.RLock()
        self._json_path = json_path
        self._data: Dict[str, List[Dict[str, Any]]] = {c: [] for c in COLLECTIONS}
        if json_path and os.path.exists(json_path):
            try:
                with open(json_path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    for col in COLLECTIONS:
                        self._data[col] = loaded.get(col, [])
                    for col, rows in loaded.items():
                        if col not in self._data and isinstance(rows, list):
                            self._data[col] = rows
            except (OSError, json.JSONDecodeError):
                pass

    def _persist(self) -> None:
        if not self._json_path:
            return
        try:
            with open(self._json_path, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, indent=2)
        except OSError:
            pass

    def list_collection_names(self) -> List[str]:
        return list(COLLECTIONS)

    def __getitem__(self, name: str) -> LocalCollection:
        return LocalCollection(name, self)


def _mask_mongo_uri(uri: str) -> str:
    """Mask password credentials in a MongoDB URI before logging or returning it."""
    if not uri:
        return "<not configured>"
    return re.sub(r"(mongodb(?:\+srv)?://[^:/?#\s]+:)([^@/?#\s]+)(@)", r"\1****\3", uri)


FEMALE_AVATARS: List[str] = [
    "/static/images/avatars/female_1.jpg",
    "/static/images/avatars/female_2.jpg",
    "/static/images/avatars/female_3.jpg",
]
MALE_AVATARS: List[str] = [
    "/static/images/avatars/male_1.jpg",
    "/static/images/avatars/male_2.jpg",
    "/static/images/avatars/male_3.jpg",
]

_KNOWN_MALE_NAMES = {
    "arun", "rohan", "karthik", "vikram", "suresh", "ramesh", "raj", "rajesh",
    "kiran", "ajay", "rahul", "vijay", "sanjay", "manoj", "prakash", "deepak",
    "kumar", "mohammed", "ali", "arjun", "varun", "nikhil", "aditya", "siddharth",
    "vivek", "harish", "ganesh", "nitin", "mahesh", "praveen", "tarun", "vishal",
    "ashok", "amit", "ankit", "dev", "ravi", "shiva", "mohan", "gopal", "bala",
    "naveen", "satish", "sunil", "manish", "rohit", "akash", "pradeep", "krishna",
}
_KNOWN_FEMALE_NAMES = {
    "ananya", "priya", "zoya", "meera", "kavya", "divya", "lakshmi", "sneha",
    "pooja", "revathi", "deepa", "rekha", "neha", "shreya", "aishwarya", "radha",
    "geetha", "nisha", "sita", "swathi", "vidya", "rani", "sunita", "maya",
    "farah", "ayesha", "fatima", "noor", "bhavna", "shobha", "uma", "anjali",
    "aditi", "kriti", "nandini", "padma", "preethi", "saranya", "sindhu", "vandana",
}


def is_placeholder_avatar(url: str) -> bool:
    """Return True when avatar is empty or uses a generic placeholder/external demo URL."""
    val = str(url or "").strip()
    if not val:
        return True
    low = val.lower()
    return (
        low.startswith("data:image/svg")
        or "gck-logo" in low
        or "images.pexels.com" in low
    )


def resolve_default_user_id(email: str = "", role: str = "customer") -> str:
    """Derive a stable canonical user_id from authenticated email and role."""
    key = f"{str(role or 'customer').strip().lower()}::{str(email or '').strip().lower()}"
    return f"USR-{hashlib.md5(key.encode('utf-8')).hexdigest()[:10].upper()}"


def resolve_default_human_avatar(
    name: str = "",
    email: str = "",
    role: str = "customer",
    gender: str = "",
) -> str:
    """Assign a consistent, gender-matched realistic human portrait photograph."""
    g = str(gender or "").strip().lower()
    inferred_female: Optional[bool] = None
    if g in ("female", "f", "woman"):
        inferred_female = True
    elif g in ("male", "m", "man"):
        inferred_female = False
    else:
        tokens = [t for t in re.split(r"[^a-z]+", str(name or "").lower()) if t]
        first = tokens[0] if tokens else ""
        if any(t in _KNOWN_FEMALE_NAMES for t in tokens):
            inferred_female = True
        elif any(t in _KNOWN_MALE_NAMES for t in tokens):
            inferred_female = False
        elif len(first) > 2 and first.endswith(("a", "i", "y")):
            inferred_female = True
        elif first:
            inferred_female = False
        else:
            inferred_female = role == "chef"

    pool = FEMALE_AVATARS if inferred_female else MALE_AVATARS
    seed_key = (str(email or "").strip() or str(name or "").strip() or str(role or "customer")).lower()
    digest = hashlib.md5(seed_key.encode("utf-8")).hexdigest()
    return pool[int(digest[:8], 16) % len(pool)]


CURATED_FOOD_CATEGORY_MAP: Dict[str, Dict[str, Any]] = {
    "idly": {"food_type": "Normal Foods", "category": "Breakfast", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "dosai": {"food_type": "Normal Foods", "category": "Breakfast", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "poori": {"food_type": "Normal Foods", "category": "Breakfast", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "chapathi": {"food_type": "Normal Foods", "category": "Breakfast", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "pongal": {"food_type": "Normal Foods", "category": "Breakfast", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "veg meals": {"food_type": "Normal Foods", "category": "Lunch", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "non-veg meals": {"food_type": "Normal Foods", "category": "Lunch", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "lemon rice": {"food_type": "Normal Foods", "category": "Lunch", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "tomato rice": {"food_type": "Normal Foods", "category": "Lunch", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "curd rice": {"food_type": "Normal Foods", "category": "Lunch", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "chicken biryani": {"food_type": "Normal Foods", "category": "Lunch", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "mutton biryani": {"food_type": "Normal Foods", "category": "Lunch", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "parotta": {"food_type": "Normal Foods", "category": "Dinner", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "samosa": {"food_type": "Normal Foods", "category": "Snacks", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "veg puffs": {"food_type": "Normal Foods", "category": "Snacks", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "egg puffs": {"food_type": "Normal Foods", "category": "Snacks", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""},
    "ragi idly": {"food_type": "Healthy Foods", "category": "Healthy Foods", "is_healthy": True, "is_drink": False, "healthy_subcategory": "Healthy Foods"},
    "oats idly": {"food_type": "Healthy Foods", "category": "Healthy Foods", "is_healthy": True, "is_drink": False, "healthy_subcategory": "Healthy Foods"},
    "millet dosa": {"food_type": "Healthy Foods", "category": "Healthy Foods", "is_healthy": True, "is_drink": False, "healthy_subcategory": "Healthy Foods"},
    "wheat dosa": {"food_type": "Healthy Foods", "category": "Healthy Foods", "is_healthy": True, "is_drink": False, "healthy_subcategory": "Healthy Foods"},
    "chickpea salad": {"food_type": "Healthy Foods", "category": "Healthy Foods", "is_healthy": True, "is_drink": False, "healthy_subcategory": "Healthy Foods"},
    "sprouts salad": {"food_type": "Healthy Foods", "category": "Healthy Foods", "is_healthy": True, "is_drink": False, "healthy_subcategory": "Healthy Foods"},
    "ragi cookies": {"food_type": "Healthy Foods", "category": "Healthy Foods", "is_healthy": True, "is_drink": False, "healthy_subcategory": "Healthy Foods"},
    "sprouts chaat": {"food_type": "Healthy Foods", "category": "Healthy Foods", "is_healthy": True, "is_drink": False, "healthy_subcategory": "Healthy Foods"},
    "abc juice (apple, beetroot, carrot)": {"food_type": "Healthy Drinks", "category": "Healthy Drinks", "is_healthy": True, "is_drink": True, "healthy_subcategory": "Healthy Drinks"},
    "abc juice": {"food_type": "Healthy Drinks", "category": "Healthy Drinks", "is_healthy": True, "is_drink": True, "healthy_subcategory": "Healthy Drinks"},
    "lemon juice": {"food_type": "Healthy Drinks", "category": "Healthy Drinks", "is_healthy": True, "is_drink": True, "healthy_subcategory": "Healthy Drinks"},
    "buttermilk": {"food_type": "Healthy Drinks", "category": "Healthy Drinks", "is_healthy": True, "is_drink": True, "healthy_subcategory": "Healthy Drinks"},
}


def resolve_food_category_mapping(
    name: str,
    fallback_food_type: str = "",
    fallback_category: str = "",
    fallback_healthy: bool = False,
    fallback_subcat: str = "",
) -> Dict[str, Any]:
    """Automatically map food items to their exact Normal Foods, Healthy Foods, or Healthy Drinks category."""
    key = (name or "").strip().lower()
    if key in CURATED_FOOD_CATEGORY_MAP:
        return dict(CURATED_FOOD_CATEGORY_MAP[key])

    sub_l = (fallback_subcat or "").strip().lower()
    cat_l = (fallback_category or "").strip().lower()
    ft_l = (fallback_food_type or "").strip().lower()
    if (
        not fallback_healthy
        and ft_l not in ("healthy", "healthy foods", "healthy drinks")
        and cat_l in ("drinks", "beverages")
    ):
        return {
            "food_type": "Normal Foods",
            "category": "Drinks",
            "is_healthy": False,
            "is_drink": True,
            "healthy_subcategory": "",
        }
    if any(w in key for w in ("abc juice", "lemon juice", "buttermilk", "neer mor", "juice", "smoothie")) or cat_l == "healthy drinks" or sub_l == "healthy drinks" or ft_l == "healthy drinks":
        return {
            "food_type": "Healthy Drinks",
            "category": "Healthy Drinks",
            "is_healthy": True,
            "is_drink": True,
            "healthy_subcategory": fallback_subcat or "Healthy Drinks",
        }
    if (
        fallback_healthy
        or ft_l in ("healthy", "healthy foods")
        or cat_l == "healthy foods"
        or any(w in key for w in ("ragi", "oats", "millet", "wheat dosa", "chickpea salad", "sprouts", "protein"))
    ):
        return {
            "food_type": "Healthy Foods",
            "category": fallback_subcat or fallback_category or "Healthy Foods",
            "is_healthy": True,
            "is_drink": False,
            "healthy_subcategory": fallback_subcat or "Healthy Foods",
        }
    if any(w in key for w in ("parotta", "barotta")):
        return {"food_type": "Normal Foods", "category": "Dinner", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""}
    if any(w in key for w in ("samosa", "puffs", "puff")):
        return {"food_type": "Normal Foods", "category": "Snacks", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""}
    if any(w in key for w in ("meals", "lemon rice", "tomato rice", "curd rice", "biryani")):
        return {"food_type": "Normal Foods", "category": "Lunch", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""}
    if any(w in key for w in ("idly", "idli", "dosai", "dosa", "poori", "chapathi", "chapati", "pongal")):
        return {"food_type": "Normal Foods", "category": "Breakfast", "is_healthy": False, "is_drink": False, "healthy_subcategory": ""}

    resolved_cat = fallback_category or "Breakfast"
    return {
        "food_type": "Normal Foods",
        "category": resolved_cat,
        "is_healthy": False,
        "is_drink": False,
        "healthy_subcategory": "",
    }


class DatabaseManager:
    """Manages connection to MongoDB / Atlas with automatic fallback and seeding."""

    def __init__(self, persist_fallback: bool = True) -> None:
        self.mode = "local_fallback"
        self.connected = False
        self.db_name = os.getenv("MONGO_DB_NAME", "gated_community_kitchen").strip() or "gated_community_kitchen"
        self.mongo_uri_masked = "<not configured>"
        self.connection_error: Optional[str] = None
        self.fallback_target = "in-memory"
        self.client: Optional[MongoClient] = None
        self.db: Any = None
        self._persist_fallback = persist_fallback
        self._connect()
        self.ensure_indexes_and_seed()

    def _connect(self) -> None:
        mongo_uri = os.getenv("MONGO_URI", "").strip()
        self.db_name = os.getenv("MONGO_DB_NAME", "gated_community_kitchen").strip() or "gated_community_kitchen"
        self.mongo_uri_masked = _mask_mongo_uri(mongo_uri)

        if os.getenv("GCK_FORCE_LOCAL_DB"):
            self.connection_error = "GCK_FORCE_LOCAL_DB=1 (forced local fallback)"
        elif not mongo_uri:
            self.connection_error = "MONGO_URI is not set"
        else:
            try:
                kwargs: Dict[str, Any] = {"serverSelectionTimeoutMS": 2500}
                if mongo_uri.startswith("mongodb+srv://") or "tls=true" in mongo_uri.lower():
                    kwargs["tlsCAFile"] = certifi.where()
                client = MongoClient(mongo_uri, **kwargs)
                client.admin.command("ping")
                self.client = client
                self.db = client[self.db_name]
                self.mode = "mongodb"
                self.connected = True
                self.connection_error = None
                logger.info(
                    "Database status: CONNECTED | mode=%s | url=%s | db_name=%s | collections=%d",
                    self.mode,
                    self.mongo_uri_masked,
                    self.db_name,
                    len(COLLECTIONS),
                )
                return
            except PyMongoError as exc:
                self.connection_error = str(exc)

        fallback_path = (
            os.path.join(os.path.dirname(__file__), "local_fallback_db.json")
            if self._persist_fallback
            else None
        )
        self.db = LocalDatabase(json_path=fallback_path)
        self.mode = "local_fallback"
        self.connected = False
        self.fallback_target = fallback_path or "in-memory"
        logger.warning(
            "Database status: NOT CONNECTED to MongoDB | mode=%s | url=%s | db_name=%s | fallback=%s | reason=%s",
            self.mode,
            self.mongo_uri_masked,
            self.db_name,
            self.fallback_target,
            self.connection_error,
        )

    def get_status(self) -> Dict[str, Any]:
        """Return safe database connection metadata for logs and health checks."""
        return {
            "connected": self.connected,
            "mode": self.mode,
            "db_name": self.db_name,
            "url": self.mongo_uri_masked,
            "fallback_target": None if self.connected else self.fallback_target,
            "error": self.connection_error,
        }

    def collection(self, name: str) -> Any:
        return self.db[name]

    def ensure_indexes_and_seed(self) -> None:
        """Create baseline indexes and seed ONLY core accounts/promotions; never pre-populate food items or sample data."""
        self.db["users"].create_index("email", unique=True)
        self.db["food_items"].create_index("id", unique=True)
        self.db["orders"].create_index("id", unique=True)
        self.db["promotions"].create_index("code", unique=True)

        if self.db["users"].count_documents({}) == 0:
            self._seed_users_and_profiles()
        if self.db["promotions"].count_documents({}) == 0:
            self._seed_promotions()
        if self.db["marketing_analytics"].count_documents({}) == 0:
            self._seed_empty_analytics()
        if self.db["food_items"].count_documents({}) == 0:
            self._seed_curated_customer_menu()

    def _seed_curated_customer_menu(self) -> None:
        """Seed ONLY the exact 27 curated dishes organized into Normal Foods, Healthy Foods, and Healthy Drinks."""
        now = _utc_now_iso()
        curated = [
            # 1. Normal Foods -> Breakfast (5)
            {"id": 101, "name": "Idly", "diet": "Veg", "price": 45, "description": "Four soft steamed homemade idlis served fresh with aromatic sambar and coconut chutney.", "img": "/static/images/menu/idly.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204", "is_special": True},
            {"id": 102, "name": "Dosai", "diet": "Veg", "price": 65, "description": "Crispy golden South Indian roast dosai served hot with coconut chutney and tiffin sambar.", "img": "/static/images/menu/dosai.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204"},
            {"id": 103, "name": "Poori", "diet": "Veg", "price": 60, "description": "Three fluffy golden wheat pooris paired with comforting turmeric potato masala.", "img": "/static/images/menu/poori.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204"},
            {"id": 104, "name": "Chapathi", "diet": "Veg", "price": 55, "description": "Soft whole-wheat phulka chapathis served warm with homestyle vegetable kurma curry.", "img": "/static/images/menu/chapathi.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204"},
            {"id": 105, "name": "Pongal", "diet": "Veg", "price": 65, "description": "Creamy ghee-tempered ven pongal studded with roasted cashews, black pepper, and curry leaves.", "img": "/static/images/menu/pongal.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204"},
            # 1. Normal Foods -> Lunch (7)
            {"id": 106, "name": "Veg Meals", "diet": "Veg", "price": 130, "description": "Wholesome traditional South Indian vegetarian lunch thali with rice, sambar, rasam, poriyal, curd, and appalam.", "img": "/static/images/menu/veg-meals.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204"},
            {"id": 107, "name": "Non-Veg Meals", "diet": "Non-Veg", "price": 180, "description": "Complete South Indian non-veg lunch platter with steamed rice, homestyle chicken curry, fish fry, rasam, and boiled egg.", "img": "/static/images/menu/non-veg-meals.jpg", "chef": "Zoya's Spice Box", "chef_email": "zoya.chef@emeraldheights.in", "flat": "Flat B-305"},
            {"id": 108, "name": "Lemon Rice", "diet": "Veg", "price": 70, "description": "Fragrant turmeric-tossed lemon rice tempered with roasted peanuts, mustard seeds, and crisp curry leaves.", "img": "/static/images/menu/lemon-rice.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204"},
            {"id": 109, "name": "Tomato Rice", "diet": "Veg", "price": 75, "description": "Tangy home-cooked thakkali sadam simmered with ripe tomatoes, whole spices, and onion raita.", "img": "/static/images/menu/tomato-rice.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204"},
            {"id": 110, "name": "Curd Rice", "diet": "Veg", "price": 65, "description": "Cooling creamy yogurt rice tempered with ginger, mustard seeds, curry leaves, and pomegranate jewels.", "img": "/static/images/menu/curd-rice.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204"},
            {"id": 111, "name": "Chicken Biryani", "diet": "Non-Veg", "price": 210, "description": "Aromatic long-grain basmati chicken dum biryani cooked with saffron, mint, caramelized onions, and raita.", "img": "/static/images/menu/chicken-biryani.jpg", "chef": "Zoya's Spice Box", "chef_email": "zoya.chef@emeraldheights.in", "flat": "Flat B-305", "is_special": True},
            {"id": 112, "name": "Mutton Biryani", "diet": "Non-Veg", "price": 260, "description": "Rich slow-cooked mutton dum biryani layered with tender spiced mutton pieces and aged basmati rice.", "img": "/static/images/menu/mutton-biryani.jpg", "chef": "Zoya's Spice Box", "chef_email": "zoya.chef@emeraldheights.in", "flat": "Flat B-305"},
            # 1. Normal Foods -> Dinner (1)
            {"id": 113, "name": "Parotta", "diet": "Veg", "price": 75, "description": "Flaky golden multi-layered Malabar parottas served piping hot with spiced home salna gravy.", "img": "/static/images/menu/parotta.jpg", "chef": "Zoya's Spice Box", "chef_email": "zoya.chef@emeraldheights.in", "flat": "Flat B-305"},
            # 1. Normal Foods -> Snacks (3)
            {"id": 114, "name": "Samosa", "diet": "Veg", "price": 40, "description": "Crispy golden triangular pastry stuffed with spiced potatoes and green peas, served with chutneys.", "img": "/static/images/menu/samosa.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204"},
            {"id": 115, "name": "Veg Puffs", "diet": "Veg", "price": 35, "description": "Flaky oven-baked puff pastry filled with savory spiced mixed vegetables and caramelized onions.", "img": "/static/images/menu/veg-puffs.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204"},
            {"id": 116, "name": "Egg Puffs", "diet": "Non-Veg", "price": 45, "description": "Golden crispy baked puff pastry stuffed with spiced masala boiled egg and onion roast.", "img": "/static/images/menu/egg-puffs.jpg", "chef": "Zoya's Spice Box", "chef_email": "zoya.chef@emeraldheights.in", "flat": "Flat B-305"},
            # 2. Healthy Foods (8)
            {"id": 117, "name": "Ragi Idly", "diet": "Veg", "price": 65, "description": "Steamed finger-millet idlis served light with fresh coconut chutney and drumstick sambar.", "img": "/static/images/menu/ragi-idly.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204", "ingredients": ["Finger millet (ragi)", "Idli rice", "Urad dal", "Fenugreek"], "nutrition": {"calories": "210 kcal", "protein": "7.5g", "fiber": "5.2g"}, "protein_grams": "7.5g protein", "health_benefits": ["Naturally rich in dietary calcium and iron for bone strength.", "High-fiber whole finger millet supports steady blood sugar release."]},
            {"id": 118, "name": "Oats Idly", "diet": "Veg", "price": 70, "description": "Fluffy steamed rolled-oats idlis tempered with grated carrots, mustard seeds, and green herbs.", "img": "/static/images/menu/oats-idly.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204", "ingredients": ["Rolled oats", "Curd", "Grated carrot", "Mustard seeds", "Coriander"], "nutrition": {"calories": "195 kcal", "protein": "8g", "fiber": "5g"}, "protein_grams": "8g protein", "health_benefits": ["Contains oat beta-glucan soluble fiber that supports heart health and cholesterol balance.", "Light, oil-free steamed breakfast ideal for weight management."]},
            {"id": 119, "name": "Millet Dosa", "diet": "Veg", "price": 80, "description": "Crisp lacy multi-millet dosa prepared on a cast-iron tawa with wholesome fermented batter.", "img": "/static/images/menu/millet-dosa.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204", "ingredients": ["Foxtail & pearl millet", "Urad dal", "Fenugreek", "Cold-pressed oil"], "nutrition": {"calories": "240 kcal", "protein": "9g", "fiber": "6g"}, "protein_grams": "9g protein", "health_benefits": ["Low-glycemic ancient millets prevent mid-morning energy crashes.", "Packed with gut-friendly natural probiotics and micronutrients."]},
            {"id": 120, "name": "Wheat Dosa", "diet": "Veg", "price": 70, "description": "Homemade whole-wheat flour dosa spiced gently with cumin, curry leaves, and black pepper.", "img": "/static/images/menu/wheat-dosa.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204", "ingredients": ["Whole wheat flour", "Rice flour", "Cumin", "Curry leaves", "Black pepper"], "nutrition": {"calories": "230 kcal", "protein": "7g", "fiber": "4.5g"}, "protein_grams": "7g protein", "health_benefits": ["Made from 100% whole wheat grain for sustained complex carbohydrates.", "Easy to digest everyday meal cooked with minimal cold-pressed oil."]},
            {"id": 121, "name": "Chickpea Salad", "diet": "Veg", "price": 95, "description": "Protein-rich boiled kabuli chana tossed with crisp cucumber, tomato, red onion, and lemon dressing.", "img": "/static/images/menu/chickpea-salad.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204", "ingredients": ["Boiled chickpeas", "Cucumber", "Tomato", "Red onion", "Lemon juice", "Coriander"], "nutrition": {"calories": "265 kcal", "protein": "14g", "fiber": "9g"}, "protein_grams": "14g protein", "health_benefits": ["Delivers 14g of plant protein and prebiotic fiber for lasting satiety.", "Fresh raw vegetables and lemon provide vitamin C for improved iron absorption."]},
            {"id": 122, "name": "Sprouts Salad", "diet": "Veg", "price": 90, "description": "Crunchy fresh green moong sprouts tossed with diced veggies, pomegranate, and roasted cumin.", "img": "/static/images/menu/sprouts-salad.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204", "ingredients": ["Green moong sprouts", "Cucumber", "Carrot", "Pomegranate", "Lemon", "Cumin"], "nutrition": {"calories": "185 kcal", "protein": "12g", "fiber": "7.5g"}, "protein_grams": "12g protein", "health_benefits": ["Sprouting boosts live digestive enzymes and bioavailable B-vitamins.", "Low-calorie, high-protein snack supporting metabolism and hydration."]},
            {"id": 123, "name": "Ragi Cookies", "diet": "Veg", "price": 85, "description": "Rustic oven-baked finger millet cookies lightly sweetened with unrefined jaggery and nuts.", "img": "/static/images/menu/ragi-cookies.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204", "ingredients": ["Ragi flour", "Jaggery", "A2 butter", "Cardamom", "Crushed almonds"], "nutrition": {"calories": "190 kcal", "protein": "5g", "fiber": "4g"}, "protein_grams": "5g protein", "health_benefits": ["Zero refined maida or white sugar — naturally rich in ragi calcium and iron.", "Healthy tea-time snack enriched with antioxidant-rich jaggery."]},
            {"id": 124, "name": "Sprouts Chaat", "diet": "Veg", "price": 85, "description": "Tangy spiced moong sprouts chaat garnished with chopped onion, tomato, cilantro, and lemon.", "img": "/static/images/menu/sprouts-chaat.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204", "ingredients": ["Steamed moong sprouts", "Onion", "Tomato", "Pomegranate", "Mint chutney", "Chaat spice"], "nutrition": {"calories": "210 kcal", "protein": "13g", "fiber": "8g"}, "protein_grams": "13g protein", "health_benefits": ["High plant protein and soluble fiber keep evening cravings satisfied.", "Steamed sprouts paired with fresh herbs support healthy gut digestion."]},
            # 3. Healthy Drinks (3)
            {"id": 125, "name": "ABC Juice (Apple, Beetroot, Carrot)", "diet": "Veg", "price": 90, "description": "Freshly cold-pressed blend of crisp red apples, earthy beetroot, and sweet carrots with zero added sugar.", "img": "/static/images/menu/abc-juice.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204", "ingredients": ["Fresh red apple", "Beetroot", "Carrot", "Hint of ginger & lemon"], "nutrition": {"calories": "115 kcal", "protein": "2g", "fiber": "3.5g"}, "health_benefits": ["Rich in betalains, beta-carotene, and antioxidants for skin glow and immunity.", "Supports healthy hemoglobin levels and natural heart circulation."]},
            {"id": 126, "name": "Lemon Juice", "diet": "Veg", "price": 45, "description": "Refreshing freshly squeezed lemon cooler lightly balanced with mint leaves and a pinch of rock salt.", "img": "/static/images/menu/lemon-juice.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204", "ingredients": ["Fresh lemon", "Mint leaves", "Chilled filtered water", "Black salt"], "nutrition": {"calories": "35 kcal", "protein": "0.5g", "fiber": "0.5g"}, "health_benefits": ["Concentrated natural Vitamin C supports daily immune defense and hydration.", "Alkalizing citrus electrolytes replenish fluids quickly in warm weather."]},
            {"id": 127, "name": "Buttermilk", "diet": "Veg", "price": 40, "description": "Traditional chilled South Indian neer mor whisked with crushed ginger, green chili, curry leaves, and coriander.", "img": "/static/images/menu/buttermilk.jpg", "chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in", "flat": "Flat A-204", "ingredients": ["Cultured fresh curd", "Ginger", "Curry leaves", "Green chili", "Coriander", "Hing"], "nutrition": {"calories": "55 kcal", "protein": "3g", "fiber": "0.2g"}, "protein_grams": "3g protein", "health_benefits": ["Natural probiotic cultures promote healthy gut microbiome and smooth digestion.", "Ginger, curry leaves, and hing soothe acidity and cool the body after meals."]},
        ]

        docs = []
        inv_docs = []
        for item in curated:
            mapped = resolve_food_category_mapping(item["name"])
            doc = {
                "id": item["id"],
                "name": item["name"],
                "subtitle": item["description"],
                "description": item["description"],
                "food_type": mapped["food_type"],
                "category": mapped["category"],
                "is_healthy": mapped["is_healthy"],
                "is_drink": mapped["is_drink"],
                "healthy_subcategory": mapped["healthy_subcategory"],
                "diet": item["diet"],
                "price": item["price"],
                "chef": item["chef"],
                "chef_email": item["chef_email"],
                "flat": item["flat"],
                "availableQty": 15,
                "maxDailyQty": 25,
                "available": True,
                "published": True,
                "is_special": bool(item.get("is_special", False)),
                "acceptPreorder": False,
                "preorderLimit": 0,
                "rating": 0.0,
                "img": item["img"],
                "ingredients": item.get("ingredients", []),
                "nutrition": item.get("nutrition", {}),
                "protein_grams": item.get("protein_grams", ""),
                "health_benefits": item.get("health_benefits", []),
                "created_at": now,
            }
            docs.append(doc)
            inv_docs.append({
                "dish_id": doc["id"],
                "dish_name": doc["name"],
                "chef": doc["chef"],
                "batch_qty": doc["maxDailyQty"],
                "remaining_qty": doc["availableQty"],
                "updated_at": now,
            })
        self.db["food_items"].insert_many(docs)
        self.db["food_inventory"].insert_many(inv_docs)

    def _seed_empty_analytics(self) -> None:
        """Initialize empty real-record analytics baseline with zero fake sales."""
        self.db["marketing_analytics"].insert_one({
            "metric_key": "dashboard_summary",
            "total_gross_revenue": 0,
            "net_profit": 0,
            "active_subscriptions": 0,
            "community_rating": 0,
        })

    def seed_legacy_demo_data_for_tests(self) -> None:
        """Populate baseline catalog/orders ONLY when explicitly requested by backward-compatible test cases."""
        self.db["food_items"].delete_many({})
        self.db["food_inventory"].delete_many({})
        self._seed_food_catalog()
        self._ensure_healthy_catalog_items()
        if self.db["orders"].count_documents({}) == 0:
            self._seed_orders_and_payments()
        if self.db["reviews"].count_documents({}) == 0:
            self._seed_reviews()
        if self.db["chat_messages"].count_documents({}) == 0:
            self._seed_chat_messages()
        if self.db["notifications"].count_documents({}) == 0:
            self._seed_notifications()
        if self.db["food_waste_records"].count_documents({}) == 0:
            self._seed_waste_records()
        if self.db["marketing_campaigns"].count_documents({}) == 0:
            self._seed_marketing()

    def _ensure_healthy_catalog_items(self) -> None:
        """Idempotently ensure dedicated Healthy Food dishes exist across all 5 healthy categories."""
        now = _utc_now_iso()
        healthy_items = [
            {
                "id": 201,
                "name": "Ragi & Oats Vegetable Chilla",
                "subtitle": "Whole-grain millet savory crepes",
                "description": "Wholesome finger millet (ragi) and rolled oats chillas cooked on a light cast-iron tawa with grated carrot, onion, fresh coriander, and homemade mint chutney.",
                "category": "Breakfast",
                "is_healthy": True,
                "healthy_subcategory": "Healthy Breakfast",
                "diet": "Veg",
                "price": 85,
                "chef": "Priya's Home Kitchen",
                "chef_email": "priya.chef@emeraldheights.in",
                "flat": "Flat A-204",
                "availableQty": 14,
                "maxDailyQty": 25,
                "available": True,
                "is_special": False,
                "acceptPreorder": True,
                "preorderLimit": 15,
                "rating": 4.9,
                "ingredients": ["Finger millet (Ragi) flour", "Rolled oats", "Carrot", "Onion", "Fresh coriander", "Curd", "Sesame oil (minimal)"],
                "nutrition": {"calories": "265 kcal", "protein": "11g protein", "carbs": "38g", "fiber": "7g", "fat": "6g"},
                "protein_grams": "11g protein",
                "health_benefits": [
                    "Provides natural dietary calcium from finger millet (ragi) and soluble beta-glucan fiber from oats.",
                    "Delivers steady morning energy with complex whole-grain carbohydrates instead of refined flour.",
                    "Prepared with minimal cold-pressed oil for a light, comfortable morning meal.",
                ],
                "ideal_for": "Residents looking for a wholesome, fiber-rich vegetarian breakfast or steady morning energy before work or school.",
                "img": "https://images.pexels.com/photos/5410400/pexels-photo-5410400.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
            {
                "id": 202,
                "name": "Sprouted Moong & Paneer Poha Bowl",
                "subtitle": "Light steamed poha with protein sprouts",
                "description": "Traditional red-rice flattened poha tossed with steamed green moong sprouts, grated paneer, roasted peanuts, curry leaves, turmeric, and fresh lemon juice.",
                "category": "Breakfast",
                "is_healthy": True,
                "healthy_subcategory": "Healthy Breakfast",
                "diet": "Veg",
                "price": 95,
                "chef": "Priya's Home Kitchen",
                "chef_email": "priya.chef@emeraldheights.in",
                "flat": "Flat A-204",
                "availableQty": 12,
                "maxDailyQty": 20,
                "available": True,
                "is_special": True,
                "acceptPreorder": True,
                "preorderLimit": 15,
                "rating": 4.8,
                "ingredients": ["Red rice poha", "Sprouted green moong", "Low-fat paneer", "Roasted peanuts", "Curry leaves", "Turmeric", "Fresh lemon"],
                "nutrition": {"calories": "310 kcal", "protein": "15g protein", "carbs": "39g", "fiber": "6.5g", "fat": "9g"},
                "protein_grams": "15g protein",
                "health_benefits": [
                    "Combines sprouted green gram and cottage cheese for a balanced vegetarian amino-acid profile.",
                    "Gentle on the stomach with naturally fermented/steamed sprouts and aromatic curry leaves.",
                    "Fresh lemon adds vitamin C that supports iron absorption from plant ingredients.",
                ],
                "ideal_for": "Working professionals, students, and active seniors seeking a light yet satiating breakfast.",
                "img": "https://images.pexels.com/photos/1640777/pexels-photo-1640777.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
            {
                "id": 203,
                "name": "Foxtail Millet Dal Khichdi & Kadhi",
                "subtitle": "Comforting millet bowl & probiotic kadhi",
                "description": "Slow-simmered foxtail millet and split yellow moong dal folded with spinach and bottle gourd, finished with mild cumin-hing tempering and buttermilk kadhi.",
                "category": "Lunch",
                "is_healthy": True,
                "healthy_subcategory": "Healthy Lunch",
                "diet": "Veg",
                "price": 140,
                "chef": "Priya's Home Kitchen",
                "chef_email": "priya.chef@emeraldheights.in",
                "flat": "Flat A-204",
                "availableQty": 10,
                "maxDailyQty": 18,
                "available": True,
                "is_special": False,
                "acceptPreorder": True,
                "preorderLimit": 15,
                "rating": 4.9,
                "ingredients": ["Foxtail millet", "Split yellow moong dal", "Spinach", "Bottle gourd", "Homemade buttermilk", "Cumin & hing", "1 tsp A2 ghee"],
                "nutrition": {"calories": "380 kcal", "protein": "16g protein", "carbs": "54g", "fiber": "9g", "fat": "8g"},
                "protein_grams": "16g protein",
                "health_benefits": [
                    "Rich in plant fiber and slow-release millet carbohydrates to keep afternoon hunger steady.",
                    "Yellow moong dal and cultured buttermilk kadhi provide easily digestible everyday protein.",
                    "Includes hydrating seasonal vegetables (spinach and bottle gourd) with gentle spices.",
                ],
                "ideal_for": "Anyone wanting a soothing, gut-friendly homemade lunch that won't cause afternoon sluggishness.",
                "img": "https://images.pexels.com/photos/2474661/pexels-photo-2474661.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
            {
                "id": 204,
                "name": "Herb-Grilled Chicken & Brown Rice Bowl",
                "subtitle": "Balanced lean protein lunch platter",
                "description": "Skinless chicken breast marinated in hung curd, garlic, and herbs, grilled juicy and plated over whole-grain brown rice with steamed broccoli and bell peppers.",
                "category": "Lunch",
                "is_healthy": True,
                "healthy_subcategory": "Healthy Lunch",
                "diet": "Non-Veg",
                "price": 210,
                "chef": "Zoya's Spice Box",
                "chef_email": "zoya.chef@emeraldheights.in",
                "flat": "Flat B-305",
                "availableQty": 10,
                "maxDailyQty": 18,
                "available": True,
                "is_special": True,
                "acceptPreorder": True,
                "preorderLimit": 15,
                "rating": 4.9,
                "ingredients": ["Skinless chicken breast", "Whole-grain brown basmati rice", "Broccoli", "Bell peppers", "Hung curd", "Garlic", "Cold-pressed olive oil"],
                "nutrition": {"calories": "445 kcal", "protein": "36g protein", "carbs": "42g", "fiber": "5.5g", "fat": "11g"},
                "protein_grams": "36g protein",
                "health_benefits": [
                    "Supplies 36g of high-quality lean animal protein per serving to support muscle maintenance.",
                    "Pairs whole-grain brown rice with colorful steamed vegetables for vitamins and minerals.",
                    "Grilled rather than deep-fried, keeping saturated fat low without sacrificing flavor.",
                ],
                "ideal_for": "Fitness enthusiasts, gym-goers, and residents prioritizing high-protein balanced midday meals.",
                "img": "https://images.pexels.com/photos/2338407/pexels-photo-2338407.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
            {
                "id": 205,
                "name": "Spiced Ragi & Badam Malt Cooler",
                "subtitle": "Chilled traditional sprouted millet drink",
                "description": "Slow-roasted sprouted ragi flour whisked smooth with skimmed milk, crushed roasted almonds, green cardamom, and a touch of unrefined palm jaggery.",
                "category": "Snacks",
                "is_healthy": True,
                "healthy_subcategory": "Healthy Drinks",
                "diet": "Veg",
                "price": 65,
                "chef": "Meera's Snacks & Tiffin",
                "chef_email": "meera.chef@emeraldheights.in",
                "flat": "Flat D-110",
                "availableQty": 16,
                "maxDailyQty": 30,
                "available": True,
                "is_special": False,
                "acceptPreorder": True,
                "preorderLimit": 20,
                "rating": 4.8,
                "ingredients": ["Sprouted ragi malt", "Roasted almonds", "Low-fat milk", "Green cardamom", "Palm jaggery"],
                "nutrition": {"calories": "165 kcal", "protein": "7g protein", "carbs": "22g", "fiber": "3.2g", "fat": "5g"},
                "protein_grams": "7g protein",
                "health_benefits": [
                    "Sprouting enhances the bioavailability of natural minerals in finger millet.",
                    "Contains vitamin E and healthy monounsaturated fats from crushed almonds.",
                    "Lightly sweetened with unrefined palm jaggery with zero artificial syrups.",
                ],
                "ideal_for": "School children, active elders, and residents seeking a nourishing evening beverage.",
                "img": "https://images.pexels.com/photos/1233319/pexels-photo-1233319.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
            {
                "id": 206,
                "name": "Fresh Amla, Mint & Ginger Buttermilk",
                "subtitle": "Churned probiotic homemade chaas",
                "description": "Freshly churned homemade yogurt buttermilk blended with grated Indian gooseberry (amla), crushed ginger, cool mint leaves, roasted cumin, and pink salt.",
                "category": "Snacks",
                "is_healthy": True,
                "healthy_subcategory": "Healthy Drinks",
                "diet": "Veg",
                "price": 45,
                "chef": "Priya's Home Kitchen",
                "chef_email": "priya.chef@emeraldheights.in",
                "flat": "Flat A-204",
                "availableQty": 18,
                "maxDailyQty": 30,
                "available": True,
                "is_special": False,
                "acceptPreorder": True,
                "preorderLimit": 20,
                "rating": 4.9,
                "ingredients": ["Homemade curd", "Fresh Indian gooseberry (Amla)", "Mint leaves", "Ginger", "Roasted cumin", "Himalayan pink salt"],
                "nutrition": {"calories": "75 kcal", "protein": "4g protein", "carbs": "8g", "fiber": "1.2g", "fat": "2.5g"},
                "protein_grams": "4g protein",
                "health_benefits": [
                    "Cultured homemade yogurt provides natural probiotics that complement digestive comfort.",
                    "Indian gooseberry (amla) is a concentrated natural source of vitamin C and antioxidants.",
                    "Low-calorie hydrating cooler with refreshing ginger and mint.",
                ],
                "ideal_for": "Residents looking for a refreshing, low-calorie digestive drink after lunch or afternoon walks.",
                "img": "https://images.pexels.com/photos/4958792/pexels-photo-4958792.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
            {
                "id": 207,
                "name": "Roasted Makhana & Kala Chana Chaat",
                "subtitle": "Crunchy foxnut & chickpea protein snack",
                "description": "Crisp dry-roasted lotus seeds and boiled black chickpeas tossed with cucumber, tomato, fresh pomegranate pearls, chaat masala, and tangy lemon.",
                "category": "Snacks",
                "is_healthy": True,
                "healthy_subcategory": "Protein Snacks",
                "diet": "Veg",
                "price": 80,
                "chef": "Meera's Snacks & Tiffin",
                "chef_email": "meera.chef@emeraldheights.in",
                "flat": "Flat D-110",
                "availableQty": 15,
                "maxDailyQty": 25,
                "available": True,
                "is_special": False,
                "acceptPreorder": True,
                "preorderLimit": 15,
                "rating": 4.8,
                "ingredients": ["Roasted foxnuts (Makhana)", "Boiled black chickpeas (Kala chana)", "Cucumber", "Tomato", "Pomegranate", "Lemon & spices"],
                "nutrition": {"calories": "225 kcal", "protein": "12g protein", "carbs": "31g", "fiber": "8g", "fat": "5g"},
                "protein_grams": "12g protein",
                "health_benefits": [
                    "Black chickpeas supply substantial plant protein and 8g dietary fiber to curb evening cravings.",
                    "Dry-roasted makhana offers light, airy crunch without deep-frying.",
                    "Fresh vegetables and pomegranate contribute natural hydration and micronutrients.",
                ],
                "ideal_for": "Tea-time snackers wanting crisp texture, fiber, and 12g protein instead of fried snacks.",
                "img": "https://images.pexels.com/photos/1211887/pexels-photo-1211887.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
            {
                "id": 208,
                "name": "Grilled Moong Dal & Paneer Tikki (3 Pcs)",
                "subtitle": "High-protein tawa-seared lentil cutlets",
                "description": "Protein-rich yellow moong dal and chickpea flour patties stuffed with herb-seasoned paneer crumble, seared golden on an iron tawa and paired with green chutney.",
                "category": "Snacks",
                "is_healthy": True,
                "healthy_subcategory": "Protein Snacks",
                "diet": "Veg",
                "price": 110,
                "chef": "Meera's Snacks & Tiffin",
                "chef_email": "meera.chef@emeraldheights.in",
                "flat": "Flat D-110",
                "availableQty": 12,
                "maxDailyQty": 20,
                "available": True,
                "is_special": True,
                "acceptPreorder": True,
                "preorderLimit": 15,
                "rating": 4.9,
                "ingredients": ["Yellow moong dal", "Chickpea flour (Besan)", "Low-fat paneer", "Ginger", "Green chilli", "Coriander-mint dip"],
                "nutrition": {"calories": "290 kcal", "protein": "18g protein", "carbs": "27g", "fiber": "6g", "fat": "10g"},
                "protein_grams": "18g protein",
                "health_benefits": [
                    "Delivers 18g vegetarian protein by pairing legumes (moong dal, besan) with fresh cottage cheese.",
                    "Tawa-seared rather than deep-fried to preserve flavor while moderating added oil.",
                    "Natural herb-mint dip replaces sugary packaged sauces.",
                ],
                "ideal_for": "Post-workout snacking, growing teens, and vegetarians boosting daily protein intake.",
                "img": "https://images.pexels.com/photos/6210959/pexels-photo-6210959.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
            {
                "id": 209,
                "name": "High-Protein Soya & Paneer Quinoa Pulao",
                "subtitle": "29g protein vegetarian power dinner",
                "description": "Fluffy cooked quinoa tossed with protein-dense soya chunks, firm paneer cubes, green peas, and mild spices, served alongside cool cucumber raita.",
                "category": "Dinner",
                "is_healthy": True,
                "healthy_subcategory": "Protein-Rich Foods",
                "diet": "Veg",
                "price": 175,
                "chef": "Priya's Home Kitchen",
                "chef_email": "priya.chef@emeraldheights.in",
                "flat": "Flat A-204",
                "availableQty": 10,
                "maxDailyQty": 18,
                "available": True,
                "is_special": True,
                "acceptPreorder": True,
                "preorderLimit": 15,
                "rating": 4.9,
                "ingredients": ["White quinoa", "Soya chunks", "Paneer", "Green peas", "Fresh curd", "Cucumber", "Whole garam masala"],
                "nutrition": {"calories": "430 kcal", "protein": "29g protein", "carbs": "44g", "fiber": "8.5g", "fat": "12g"},
                "protein_grams": "29g protein",
                "health_benefits": [
                    "Provides 29g complete protein from quinoa, soy, paneer, and yogurt raita.",
                    "Quinoa adds all nine essential amino acids plus 8.5g dietary fiber per bowl.",
                    "Balanced macronutrient ratio suitable for evening recovery without heavy refined grains.",
                ],
                "ideal_for": "Vegetarian athletes, busy residents tracking macros, and families seeking protein-dense dinners.",
                "img": "https://images.pexels.com/photos/1640774/pexels-photo-1640774.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
            {
                "id": 210,
                "name": "Pepper Egg White & Chicken Keema Wraps",
                "subtitle": "38g high-protein low-carb dinner wraps",
                "description": "Lean minced chicken breast sautéed with garlic, bell peppers, and cracked black pepper alongside soft folded egg whites inside crisp romaine lettuce cups.",
                "category": "Dinner",
                "is_healthy": True,
                "healthy_subcategory": "Protein-Rich Foods",
                "diet": "Non-Veg",
                "price": 195,
                "chef": "Zoya's Spice Box",
                "chef_email": "zoya.chef@emeraldheights.in",
                "flat": "Flat B-305",
                "availableQty": 9,
                "maxDailyQty": 16,
                "available": True,
                "is_special": False,
                "acceptPreorder": True,
                "preorderLimit": 15,
                "rating": 4.9,
                "ingredients": ["Lean chicken breast mince", "Egg whites", "Crisp romaine lettuce", "Bell peppers", "Garlic", "Crushed black pepper"],
                "nutrition": {"calories": "350 kcal", "protein": "38g protein", "carbs": "12g", "fiber": "4g", "fat": "13g"},
                "protein_grams": "38g protein",
                "health_benefits": [
                    "Delivers a concentrated 38g of lean protein from chicken breast and egg whites for muscle repair.",
                    "Naturally low in refined carbohydrates by substituting crisp lettuce cups for heavy wraps.",
                    "Rich in fresh garlic and bell peppers cooked lightly for quick evening satiety.",
                ],
                "ideal_for": "Fitness-focused residents, low-carb dinner planners, and anyone aiming for high protein intake.",
                "img": "https://images.pexels.com/photos/2097090/pexels-photo-2097090.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
        ]
        for item in healthy_items:
            if not self.db["food_items"].find_one({"id": item["id"]}):
                doc = dict(item)
                doc["created_at"] = now
                self.db["food_items"].insert_one(doc)
                if not self.db["food_inventory"].find_one({"dish_id": item["id"]}):
                    self.db["food_inventory"].insert_one({
                        "dish_id": item["id"],
                        "dish_name": item["name"],
                        "chef": item["chef"],
                        "batch_qty": item["availableQty"] + 4,
                        "remaining_qty": item["availableQty"],
                        "updated_at": now,
                    })

    def _ensure_support_chat_seed(self) -> None:
        """Ensure a baseline Admin Support chat thread exists for WhatsApp-style customer support chat."""
        if not self.db["chat_messages"].find_one({"channel": "customer_support"}):
            now = _utc_now_iso()
            self.db["chat_messages"].insert_many([
                {
                    "order_id": "SUPPORT",
                    "channel": "customer_support",
                    "sender_role": "admin",
                    "sender_name": "Emerald Heights Admin Support",
                    "sender_email": "admin@emeraldheights.in",
                    "recipient_email": "ananya@emeraldheights.in",
                    "message": "Welcome to Gated Community Kitchen Support! Ask us anything about orders, healthy meal plans, or kitchen timings.",
                    "created_at": now,
                },
            ])

    def _seed_users_and_profiles(self) -> None:
        now = _utc_now_iso()
        users = [
            {
                "email": "ananya@emeraldheights.in",
                "username": "ananya",
                "name": "Ananya Sharma",
                "role": "customer",
                "gender": "female",
                "flat_no": "B-402",
                "block": "Block B",
                "profile_picture": resolve_default_human_avatar("Ananya Sharma", "ananya@emeraldheights.in", "customer", "female"),
                "password_hash": generate_password_hash("customer123"),
                "active": True,
                "created_at": now,
            },
            {
                "email": "rohan@emeraldheights.in",
                "username": "rohan",
                "name": "Rohan Verma",
                "role": "customer",
                "gender": "male",
                "flat_no": "C-109",
                "block": "Block C",
                "profile_picture": resolve_default_human_avatar("Rohan Verma", "rohan@emeraldheights.in", "customer", "male"),
                "password_hash": generate_password_hash("customer123"),
                "active": True,
                "created_at": now,
            },
            {
                "email": "priya.chef@emeraldheights.in",
                "username": "priya",
                "name": "Priya Nair",
                "kitchen_name": "Priya's Home Kitchen",
                "role": "chef",
                "gender": "female",
                "flat_no": "A-204",
                "block": "Block A",
                "profile_pic": resolve_default_human_avatar("Priya Nair", "priya.chef@emeraldheights.in", "chef", "female"),
                "profile_picture": resolve_default_human_avatar("Priya Nair", "priya.chef@emeraldheights.in", "chef", "female"),
                "password_hash": generate_password_hash("chef123"),
                "active": True,
                "created_at": now,
            },
            {
                "email": "zoya.chef@emeraldheights.in",
                "username": "zoya",
                "name": "Zoya Khan",
                "kitchen_name": "Zoya's Spice Box",
                "role": "chef",
                "gender": "female",
                "flat_no": "B-305",
                "block": "Block B",
                "profile_pic": resolve_default_human_avatar("Zoya Khan", "zoya.chef@emeraldheights.in", "chef", "female"),
                "profile_picture": resolve_default_human_avatar("Zoya Khan", "zoya.chef@emeraldheights.in", "chef", "female"),
                "password_hash": generate_password_hash("chef123"),
                "active": True,
                "created_at": now,
            },
            {
                "email": "arun.delivery@emeraldheights.in",
                "username": "arun",
                "name": "Arun",
                "role": "delivery",
                "gender": "male",
                "flat_no": "Ground Floor",
                "block": "Block A",
                "profile_picture": resolve_default_human_avatar("Arun", "arun.delivery@emeraldheights.in", "delivery", "male"),
                "password_hash": generate_password_hash("delivery123"),
                "active": True,
                "created_at": now,
            },
            {
                "email": "admin@emeraldheights.in",
                "username": "admin",
                "name": "Emerald Heights Admin",
                "role": "admin",
                "flat_no": "Admin-01",
                "block": "Clubhouse",
                "profile_picture": resolve_default_human_avatar("Admin", "admin@emeraldheights.in", "admin", "male"),
                "password_hash": generate_password_hash("Admin@123"),
                "active": True,
                "created_at": now,
            },
        ]
        self.db["users"].insert_many(users)

        self.db["customers"].insert_many([
            {
                "email": "ananya@emeraldheights.in",
                "name": "Ananya Sharma",
                "gender": "female",
                "profile_picture": resolve_default_human_avatar("Ananya Sharma", "ananya@emeraldheights.in", "customer", "female"),
                "phone": "",
                "flat_no": "B-402",
                "block": "Block B",
                "saved_address": "",
                "wallet_balance": 2000,
                "active_subscription": None,
                "verified_resident": True,
                "created_at": now,
            },
            {
                "email": "rohan@emeraldheights.in",
                "name": "Rohan Verma",
                "gender": "male",
                "profile_picture": resolve_default_human_avatar("Rohan Verma", "rohan@emeraldheights.in", "customer", "male"),
                "phone": "",
                "flat_no": "C-109",
                "block": "Block C",
                "saved_address": "",
                "wallet_balance": 1450,
                "active_subscription": None,
                "verified_resident": True,
                "created_at": now,
            },
        ])

        self.db["chefs"].insert_many([
            {
                "email": "priya.chef@emeraldheights.in",
                "name": "Priya Nair",
                "kitchen_name": "Priya's Home Kitchen",
                "flat_no": "Flat A-204",
                "block": "Block A",
                "profile_pic": resolve_default_human_avatar("Priya Nair", "priya.chef@emeraldheights.in", "chef", "female"),
                "bio": "20+ years of traditional South Indian & homestyle cooking for neighbors.",
                "rating": 4.9,
                "verified": True,
                "availability_status": "available",
                "specialty": "South Indian & Homestyle Thali",
            },
            {
                "email": "zoya.chef@emeraldheights.in",
                "name": "Zoya Khan",
                "kitchen_name": "Zoya's Spice Box",
                "flat_no": "Flat B-305",
                "block": "Block B",
                "profile_pic": resolve_default_human_avatar("Zoya Khan", "zoya.chef@emeraldheights.in", "chef", "female"),
                "bio": "Slow-cooked Hyderabadi biryanis and authentic Mughlai home gravies.",
                "rating": 4.9,
                "verified": True,
                "availability_status": "available",
                "specialty": "Hyderabadi Biryani & Curries",
            },
            {
                "email": "meera.chef@emeraldheights.in",
                "name": "Meera Patel",
                "kitchen_name": "Meera's Snacks & Tiffin",
                "flat_no": "Flat D-110",
                "block": "Block D",
                "profile_pic": resolve_default_human_avatar("Meera Patel", "meera.chef@emeraldheights.in", "chef", "female"),
                "bio": "Crispy evening snacks, samosas, and Gujarati farsan batches.",
                "rating": 4.8,
                "verified": True,
                "availability_status": "unavailable",
                "specialty": "Evening Snacks & Tiffins",
            },
        ])

        self.db["delivery_partners"].insert_one({
            "email": "arun.delivery@emeraldheights.in",
            "name": "Arun Kumar",
            "gender": "male",
            "profile_picture": resolve_default_human_avatar("Arun Kumar", "arun.delivery@emeraldheights.in", "delivery", "male"),
            "phone": "+91 98409 11223",
            "flat_no": "Ground Floor",
            "block": "Block A",
            "vehicle": "Community E-Cart #2",
            "rating": 4.9,
            "online": True,
            "current_order_id": "#GK1025",
            "delivery_stage": 3,
            "kpi": {"new_orders": 6, "picked_up": 3, "in_delivery": 4, "completed": 12},
            "updated_at": now,
        })

    def _seed_food_catalog(self) -> None:
        now = _utc_now_iso()
        dishes = [
            {
                "id": 101,
                "name": "Homemade Idli Sambar & Chutney",
                "subtitle": "Soft steamed & aromatic",
                "description": "Four pillowy fermented rice-lentil idlis steamed fresh each morning, served with slow-simmered drumstick sambar, coconut chutney, and roasted red chilli chutney.",
                "category": "Breakfast",
                "diet": "Veg",
                "price": 65,
                "chef": "Priya's Home Kitchen",
                "chef_email": "priya.chef@emeraldheights.in",
                "flat": "Flat A-204",
                "availableQty": 14,
                "maxDailyQty": 25,
                "available": True,
                "is_special": True,
                "acceptPreorder": True,
                "preorderLimit": 20,
                "rating": 4.9,
                "img": "https://images.pexels.com/photos/4331489/pexels-photo-4331489.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
            {
                "id": 102,
                "name": "Crispy Ghee Masala Dosa",
                "subtitle": "Golden roast with potato masala",
                "description": "Crisp golden crepe brushed with pure cow ghee, filled with spiced turmeric potato masala, and paired with fresh coconut chutney and hot tiffin sambar.",
                "category": "Breakfast",
                "diet": "Veg",
                "price": 85,
                "chef": "Priya's Home Kitchen",
                "chef_email": "priya.chef@emeraldheights.in",
                "flat": "Flat A-204",
                "availableQty": 12,
                "maxDailyQty": 20,
                "available": True,
                "is_special": False,
                "acceptPreorder": True,
                "preorderLimit": 15,
                "rating": 4.8,
                "img": "https://images.pexels.com/photos/5560763/pexels-photo-5560763.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
            {
                "id": 105,
                "name": "Hyderabadi Chicken Dum Biryani",
                "subtitle": "Aromatic & flavorful dum pot",
                "description": "Long-grain aged basmati rice layered with saffron milk, caramelized onions, fresh mint, and tender spice-marinated chicken cooked on slow dum, served with cooling raita and salan.",
                "category": "Lunch",
                "diet": "Non-Veg",
                "price": 220,
                "chef": "Zoya's Spice Box",
                "chef_email": "zoya.chef@emeraldheights.in",
                "flat": "Flat B-305",
                "availableQty": 8,
                "maxDailyQty": 20,
                "available": True,
                "is_special": True,
                "acceptPreorder": True,
                "preorderLimit": 25,
                "rating": 4.9,
                "img": "https://images.pexels.com/photos/7394819/pexels-photo-7394819.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
            {
                "id": 106,
                "name": "Traditional South Indian Thali",
                "subtitle": "Wholesome homestyle platter",
                "description": "Balanced homestyle lunch platter with steamed ponni rice, paruppu sambar, pepper rasam, seasonal poriyal, kootu, crispy appalam, curd, and festival payasam.",
                "category": "Lunch",
                "diet": "Veg",
                "price": 150,
                "chef": "Priya's Home Kitchen",
                "chef_email": "priya.chef@emeraldheights.in",
                "flat": "Flat A-204",
                "availableQty": 6,
                "maxDailyQty": 15,
                "available": True,
                "is_special": False,
                "acceptPreorder": True,
                "preorderLimit": 20,
                "rating": 4.8,
                "img": "https://images.pexels.com/photos/958545/pexels-photo-958545.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
            {
                "id": 109,
                "name": "Paneer Butter Masala & Phulkas",
                "subtitle": "Rich & creamy tomato gravy",
                "description": "Soft cottage cheese cubes simmered in a velvety spiced tomato-cashew makhani gravy finished with kasuri methi, accompanied by three whole-wheat ghee phulkas.",
                "category": "Dinner",
                "diet": "Veg",
                "price": 165,
                "chef": "Priya's Home Kitchen",
                "chef_email": "priya.chef@emeraldheights.in",
                "flat": "Flat A-204",
                "availableQty": 10,
                "maxDailyQty": 18,
                "available": True,
                "is_special": True,
                "acceptPreorder": True,
                "preorderLimit": 15,
                "rating": 4.8,
                "img": "https://images.pexels.com/photos/9609838/pexels-photo-9609838.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
            {
                "id": 113,
                "name": "Crispy Punjabi Samosa (2 Pcs)",
                "subtitle": "Crunchy evening spice snack",
                "description": "Flaky golden pastry stuffed with roasted cumin, green peas, and spiced potatoes, served hot with tangy tamarind-dates chutney and fresh mint-coriander dip.",
                "category": "Snacks",
                "diet": "Veg",
                "price": 50,
                "chef": "Meera's Snacks & Tiffin",
                "chef_email": "meera.chef@emeraldheights.in",
                "flat": "Flat D-110",
                "availableQty": 12,
                "maxDailyQty": 24,
                "available": True,
                "is_special": False,
                "acceptPreorder": False,
                "preorderLimit": 0,
                "rating": 4.9,
                "img": "https://images.pexels.com/photos/4449068/pexels-photo-4449068.jpeg?auto=compress&cs=tinysrgb&w=800",
            },
        ]
        self.db["food_items"].insert_many(dishes)

        inventory_docs = [
            {
                "dish_id": d["id"],
                "dish_name": d["name"],
                "chef": d["chef"],
                "batch_qty": d["availableQty"] + 4,
                "remaining_qty": d["availableQty"],
                "updated_at": now,
            }
            for d in dishes
        ]
        self.db["food_inventory"].insert_many(inventory_docs)

    def _seed_promotions(self) -> None:
        now = datetime.now(timezone.utc)
        yr = now.year
        mo = now.month
        month_start = f"{yr}-{mo:02d}-01"
        month_end = f"{yr}-{mo:02d}-28" if mo == 2 else f"{yr}-{mo:02d}-30"
        if mo == 12:
            month_end = f"{yr}-12-31"
        promos = [
            {
                "id": 1,
                "title": "Christmas Homemade Feast",
                "description": "Celebrate December with rich homemade biryanis, plum treats & family platters.",
                "discount": 25,
                "code": "XMAS25",
                "festival_month": 12,
                "collection_category": "Dinner",
                "start_date": f"{yr}-12-01",
                "end_date": f"{yr}-12-31",
                "bg": "linear-gradient(135deg,#6D1F36,#9E2A4B)",
                "active": mo == 12,
            },
            {
                "id": 2,
                "title": "Pongal Harvest Breakfast",
                "description": "Traditional Pongal, Vadai, Idli & Sambar specials for Pongal mornings.",
                "discount": 15,
                "code": "PONGAL15",
                "festival_month": 1,
                "collection_category": "Breakfast",
                "start_date": f"{yr}-01-01",
                "end_date": f"{yr}-01-31",
                "bg": "linear-gradient(135deg,#78350f,#C49A5A)",
                "active": mo == 1,
            },
            {
                "id": 3,
                "title": "Tamil New Year Puthandu Feast",
                "description": "Authentic festive South Indian thalis & payasam collections.",
                "discount": 15,
                "code": "PUTHANDU15",
                "festival_month": 4,
                "collection_category": "Lunch",
                "start_date": f"{yr}-04-01",
                "end_date": f"{yr}-04-30",
                "bg": "linear-gradient(135deg,#14532d,#C49A5A)",
                "active": mo == 4,
            },
            {
                "id": 4,
                "title": "Diwali Lights & Sweets Offer",
                "description": "Festive snacks, samosas, biryanis & sweet hampers across Emerald Heights.",
                "discount": 20,
                "code": "DIWALI20",
                "festival_month": 11,
                "collection_category": "Snacks",
                "start_date": f"{yr}-10-15",
                "end_date": f"{yr}-11-15",
                "bg": "linear-gradient(135deg,#7c2d12,#d97706)",
                "active": mo in (10, 11),
            },
            {
                "id": 5,
                "title": "Emerald Community Special",
                "description": "Limited-period resident discount valid all month on any homemade dish.",
                "discount": 10,
                "code": "WEEKEND10",
                "festival_month": mo,
                "collection_category": "All",
                "start_date": month_start,
                "end_date": month_end,
                "bg": "linear-gradient(135deg,#4A1525,#C49A5A)",
                "active": True,
            },
            {
                "id": 6,
                "title": "Expired Summer Flash Offer",
                "description": "Past season limited offer automatically deactivated after expiry.",
                "discount": 30,
                "code": "EXPIRED30",
                "festival_month": 5,
                "collection_category": "All",
                "start_date": f"{yr - 1}-05-01",
                "end_date": f"{yr - 1}-05-15",
                "bg": "linear-gradient(135deg,#374151,#6b7280)",
                "active": False,
            },
        ]
        self.db["promotions"].insert_many(promos)

    def _seed_orders_and_payments(self) -> None:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        day_minus_1 = (now_dt - timedelta(days=1)).isoformat()
        day_minus_3 = (now_dt - timedelta(days=3)).isoformat()
        day_minus_5 = (now_dt - timedelta(days=5)).isoformat()
        orders = [
            {
                "id": "#GK1025",
                "customerName": "Ananya Sharma",
                "customerEmail": "ananya@emeraldheights.in",
                "customerFlat": "Block A, Ground Floor, Flat 001",
                "customerAddress": "Tower A, Ground Floor, Flat 001, Emerald Heights",
                "chefName": "Priya's Home Kitchen",
                "pickupFlat": "Ground Floor Kitchen",
                "itemsSummary": "2x Homemade Idli Sambar & Chutney",
                "items": [{"id": 101, "name": "Homemade Idli Sambar & Chutney", "qty": 2, "price": 65}],
                "order_type": "regular",
                "total": 130,
                "platform_commission": 13,
                "chef_net_earning": 117,
                "delivery_charge": 25,
                "delivery_commission_pct": 80,
                "delivery_commission": 20,
                "discount": 0,
                "paymentMethod": "UPI",
                "paymentStatus": "Paid via UPI QR",
                "status": "Picked Up",
                "otp": "4821",
                "deliveryPartner": "Arun Kumar",
                "deliveryPartnerEmail": "arun.delivery@emeraldheights.in",
                "deliveryPartnerPhone": "+91 98409 11223",
                "estimated_delivery_time": "7:30 PM",
                "estimated_arrival_msg": "Your order is expected to arrive by 7:30 PM.",
                "created_at": now,
            },
            {
                "id": "#ORD-1003",
                "customerName": "Rohan Verma",
                "customerEmail": "rohan@emeraldheights.in",
                "customerFlat": "Block C, C-109",
                "customerAddress": "Tower C, 1st Floor, Flat C-109, Emerald Heights",
                "chefName": "Zoya's Spice Box",
                "pickupFlat": "Flat B-305",
                "itemsSummary": "1x Hyderabadi Chicken Dum Biryani",
                "items": [{"id": 105, "name": "Hyderabadi Chicken Dum Biryani", "qty": 1, "price": 220}],
                "order_type": "special",
                "total": 220,
                "platform_commission": 22,
                "chef_net_earning": 198,
                "delivery_charge": 30,
                "delivery_commission_pct": 80,
                "delivery_commission": 24,
                "discount": 0,
                "paymentMethod": "COD",
                "paymentStatus": "Cash on Delivery",
                "status": "Food Ready for Delivery",
                "otp": "7390",
                "deliveryPartner": "",
                "deliveryPartnerEmail": "",
                "deliveryPartnerPhone": "",
                "estimated_delivery_time": "",
                "estimated_arrival_msg": "",
                "created_at": now,
            },
            {
                "id": "#GK1019",
                "customerName": "Ananya Sharma",
                "customerEmail": "ananya@emeraldheights.in",
                "customerFlat": "Block B, Flat B-402",
                "customerAddress": "Tower B, 4th Floor, Flat B-402, Emerald Heights",
                "chefName": "Priya's Home Kitchen",
                "pickupFlat": "Flat A-204",
                "itemsSummary": "1x Paneer Butter Masala & Phulkas",
                "items": [{"id": 109, "name": "Paneer Butter Masala & Phulkas", "qty": 1, "price": 165}],
                "order_type": "regular",
                "total": 165,
                "platform_commission": 17,
                "chef_net_earning": 148,
                "delivery_charge": 25,
                "delivery_commission_pct": 80,
                "delivery_commission": 20,
                "discount": 0,
                "paymentMethod": "UPI",
                "paymentStatus": "Paid via UPI QR",
                "status": "Delivered",
                "otp": "3108",
                "deliveryPartner": "Arun Kumar",
                "deliveryPartnerEmail": "arun.delivery@emeraldheights.in",
                "deliveryPartnerPhone": "+91 98409 11223",
                "estimated_delivery_time": "7:15 PM",
                "estimated_arrival_msg": "Delivered at 7:12 PM.",
                "created_at": day_minus_1,
            },
            {
                "id": "#GK1014",
                "customerName": "Rohan Verma",
                "customerEmail": "rohan@emeraldheights.in",
                "customerFlat": "Block C, C-109",
                "customerAddress": "Tower C, 1st Floor, Flat C-109, Emerald Heights",
                "chefName": "Priya's Home Kitchen",
                "pickupFlat": "Flat A-204",
                "itemsSummary": "2x Traditional South Indian Thali, 2x Crispy Ghee Masala Dosa",
                "items": [
                    {"id": 106, "name": "Traditional South Indian Thali", "qty": 2, "price": 150},
                    {"id": 102, "name": "Crispy Ghee Masala Dosa", "qty": 2, "price": 85},
                ],
                "order_type": "regular",
                "total": 470,
                "platform_commission": 47,
                "chef_net_earning": 423,
                "delivery_charge": 35,
                "delivery_commission_pct": 80,
                "delivery_commission": 28,
                "discount": 0,
                "paymentMethod": "UPI",
                "paymentStatus": "Paid via UPI QR",
                "status": "Delivered",
                "otp": "2201",
                "deliveryPartner": "Arun Kumar",
                "deliveryPartnerEmail": "arun.delivery@emeraldheights.in",
                "deliveryPartnerPhone": "+91 98409 11223",
                "estimated_delivery_time": "1:15 PM",
                "estimated_arrival_msg": "Delivered at 1:10 PM.",
                "created_at": day_minus_3,
            },
            {
                "id": "#GK1008",
                "customerName": "Ananya Sharma",
                "customerEmail": "ananya@emeraldheights.in",
                "customerFlat": "Block B, Flat B-402",
                "customerAddress": "Tower B, 4th Floor, Flat B-402, Emerald Heights",
                "chefName": "Zoya's Spice Box",
                "pickupFlat": "Flat B-305",
                "itemsSummary": "2x Hyderabadi Chicken Dum Biryani",
                "items": [{"id": 105, "name": "Hyderabadi Chicken Dum Biryani", "qty": 2, "price": 220}],
                "order_type": "special",
                "total": 440,
                "platform_commission": 44,
                "chef_net_earning": 396,
                "delivery_charge": 30,
                "delivery_commission_pct": 80,
                "delivery_commission": 24,
                "discount": 0,
                "paymentMethod": "Wallet",
                "paymentStatus": "Paid via Wallet",
                "status": "Delivered",
                "otp": "9102",
                "deliveryPartner": "Arun Kumar",
                "deliveryPartnerEmail": "arun.delivery@emeraldheights.in",
                "deliveryPartnerPhone": "+91 98409 11223",
                "estimated_delivery_time": "8:10 PM",
                "estimated_arrival_msg": "Delivered at 8:05 PM.",
                "created_at": day_minus_5,
            },
        ]
        self.db["orders"].insert_many(orders)

        self.db["payments"].insert_many([
            {
                "order_id": "#GK1025",
                "user_email": "ananya@emeraldheights.in",
                "method": "UPI",
                "upi_id": "emeraldkitchen@okicici",
                "amount": 130,
                "status": "Paid via UPI QR",
                "created_at": now,
            },
            {
                "order_id": "#ORD-1003",
                "user_email": "rohan@emeraldheights.in",
                "method": "COD",
                "amount": 220,
                "status": "Pending Cash Collection",
                "created_at": now,
            },
        ])

    def _seed_reviews(self) -> None:
        self.db["reviews"].insert_many([
            {
                "order_id": "#GK1025",
                "dish_id": 101,
                "customer_name": "Ananya Sharma",
                "flat_no": "B-402",
                "rating": 5.0,
                "comment": "Super soft idlis and authentic sambar, delivered piping hot!",
                "delivery_rating": 5.0,
                "delivery_comment": "Arun delivered right on time and handled the package carefully.",
                "delivery_partner_name": "Arun Kumar",
                "delivery_partner_email": "arun.delivery@emeraldheights.in",
                "created_at": _utc_now_iso(),
            },
            {
                "order_id": "#ORD-1003",
                "dish_id": 105,
                "customer_name": "Rohan Verma",
                "flat_no": "C-109",
                "rating": 4.9,
                "comment": "Best homemade biryani in Emerald Heights.",
                "delivery_rating": 4.8,
                "delivery_comment": "Very polite delivery partner.",
                "delivery_partner_name": "Arun Kumar",
                "delivery_partner_email": "arun.delivery@emeraldheights.in",
                "created_at": _utc_now_iso(),
            },
            {
                "order_id": "#GK1019",
                "dish_id": 109,
                "customer_name": "Ananya Sharma",
                "flat_no": "B-402",
                "rating": 5.0,
                "comment": "Creamy paneer gravy and soft phulkas!",
                "delivery_rating": 5.0,
                "delivery_comment": "Quick doorstep dropoff before estimated arrival time.",
                "delivery_partner_name": "Arun Kumar",
                "delivery_partner_email": "arun.delivery@emeraldheights.in",
                "created_at": _utc_now_iso(),
            },
        ])

    def _seed_chat_messages(self) -> None:
        now = _utc_now_iso()
        self.db["chat_messages"].insert_many([
            {
                "order_id": "#GK1025",
                "channel": "customer_chef",
                "sender_role": "customer",
                "sender_name": "Ananya Sharma",
                "sender_email": "ananya@emeraldheights.in",
                "message": "Hi Chef, please pack mild sambar if possible!",
                "created_at": now,
            },
            {
                "order_id": "#GK1025",
                "channel": "customer_chef",
                "sender_role": "chef",
                "sender_name": "Priya's Home Kitchen",
                "sender_email": "priya.chef@emeraldheights.in",
                "message": "Sure Ananya! Packed mild tiffin sambar and fresh chutney.",
                "created_at": now,
            },
            {
                "order_id": "#GK1025",
                "channel": "customer_delivery",
                "sender_role": "delivery",
                "sender_name": "Arun Kumar",
                "sender_email": "arun.delivery@emeraldheights.in",
                "message": "Picked up your order from Block A! Expected to arrive by 7:30 PM.",
                "created_at": now,
            },
        ])

    def _seed_notifications(self) -> None:
        self.db["notifications"].insert_many([
            {
                "role": "delivery",
                "recipient_email": "arun.delivery@emeraldheights.in",
                "title": "Active Apartment Dispatch",
                "message": "Order #GK1025 is ready for doorstep handoff at Block A, Ground Floor, Flat 001.",
                "read": False,
                "created_at": _utc_now_iso(),
            },
            {
                "role": "customer",
                "recipient_email": "ananya@emeraldheights.in",
                "title": "Festival Discount Live",
                "message": "Use DIWALI20 in your cart for 20% off homemade feasts.",
                "read": False,
                "created_at": _utc_now_iso(),
            },
        ])

    def _seed_waste_records(self) -> None:
        now_dt = datetime.now(timezone.utc)
        self.db["food_waste_records"].insert_many([
            {
                "dish_id": 101,
                "dish_name": "Homemade Idli Sambar & Chutney",
                "chef_name": "Priya's Home Kitchen",
                "prepared_qty": 20,
                "sold_qty": 20,
                "leftover_qty": 0,
                "date": now_dt.strftime("%Y-%m-%d"),
            },
            {
                "dish_id": 106,
                "dish_name": "Traditional South Indian Thali",
                "chef_name": "Priya's Home Kitchen",
                "prepared_qty": 15,
                "sold_qty": 12,
                "leftover_qty": 3,
                "date": (now_dt - timedelta(days=1)).strftime("%Y-%m-%d"),
            },
            {
                "dish_id": 109,
                "dish_name": "Paneer Butter Masala & Phulkas",
                "chef_name": "Priya's Home Kitchen",
                "prepared_qty": 18,
                "sold_qty": 16,
                "leftover_qty": 2,
                "date": (now_dt - timedelta(days=2)).strftime("%Y-%m-%d"),
            },
        ])

    def _seed_marketing(self) -> None:
        self.db["marketing_campaigns"].insert_many([
            {
                "id": "camp-diwali",
                "name": "Diwali Homemade Feast",
                "promo_code": "DIWALI20",
                "channel": "In-App Resident Banner",
                "status": "Active",
                "conversions": 42,
            },
            {
                "id": "camp-sub",
                "name": "Monthly Tiffin Subscription Drive",
                "promo_code": "SAVE25",
                "channel": "Tower Notice & App Hero",
                "status": "Active",
                "conversions": 18,
            },
        ])

    def _seed_analytics(self) -> None:
        self.db["marketing_analytics"].insert_one({
            "metric_key": "dashboard_summary",
            "total_gross_revenue": 14850,
            "net_profit": 6420,
            "active_subscriptions": 18,
            "community_rating": 4.9,
            "chef_weekly": {
                "labels": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Today"],
                "sales": [1450, 1180, 1690, 1320, 2150, 2680, 1980],
                "profit": [690, 520, 810, 610, 1080, 1390, 990],
            },
            "admin_weekly": {
                "labels": ["Week 1", "Week 2", "Week 3", "Week 4 (Current)"],
                "one_time": [2850, 3120, 3490, 3890],
                "subscription": [1798, 2697, 3596, 4495],
                "net_profit": [2150, 2890, 3520, 4380],
            },
            "category_share": {
                "labels": ["Lunch Meals (38%)", "Dinner Combos (29%)", "Breakfast Tiffins (21%)", "Evening Snacks (12%)"],
                "data": [38, 29, 21, 12],
            },
            "payment_split": {
                "labels": ["UPI QR Code Scan (54%)", "Cash on Delivery (28%)", "Resident Wallet (18%)"],
                "data": [54, 28, 18],
            },
            "role_breakdown": {
                "labels": ["Subscribed Customers (18)", "Regular Customers (24)", "Verified Home Chefs (6)", "Delivery Partners (4)"],
                "data": [18, 24, 6, 4],
            },
        })


_db_instance: Optional[DatabaseManager] = None


def get_db_manager(persist_fallback: bool = True) -> DatabaseManager:
    global _db_instance
    if _db_instance is None:
        _db_instance = DatabaseManager(persist_fallback=persist_fallback)
    return _db_instance


def reset_db_manager_for_tests() -> DatabaseManager:
    global _db_instance
    _db_instance = DatabaseManager(persist_fallback=False)
    return _db_instance
