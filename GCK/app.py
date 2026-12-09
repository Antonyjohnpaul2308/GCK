"""Flask backend for Gated Community Kitchen (Emerald Heights)."""

from __future__ import annotations

import base64
import calendar as cal_mod
import csv
import hashlib
import hmac
import io
import json
import logging
import math
import os
import re
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Callable, Dict, List, Optional

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request, send_from_directory, session
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from db import (
    COLLECTIONS,
    DatabaseManager,
    get_db_manager,
    is_placeholder_avatar,
    resolve_default_human_avatar,
    resolve_default_user_id,
    resolve_food_category_mapping,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("gck.app")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
DISH_UPLOADS_DIR = os.path.join(STATIC_DIR, "uploads", "dishes")
ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}


def _ensure_persistent_user_avatar(dbm: DatabaseManager, user_doc: Optional[Dict[str, Any]]) -> str:
    """Return a consistent realistic human portrait for a user, persisting it on first assignment."""
    if not user_doc:
        return resolve_default_human_avatar("", "", "customer")
    email = str(user_doc.get("email") or "").strip().lower()
    role = str(user_doc.get("role") or "customer").strip().lower()
    name = str(user_doc.get("name") or "").strip()
    gender = str(user_doc.get("gender") or "").strip().lower()

    role_col_name = "chefs" if role == "chef" else ("delivery_partners" if role == "delivery" else "customers")
    role_doc = dbm.collection(role_col_name).find_one({"email": email}) if email else None
    db_user = dbm.collection("users").find_one({"email": email}) if email else None

    candidates = [
        user_doc.get("profile_picture"),
        user_doc.get("profile_pic"),
        (db_user or {}).get("profile_picture"),
        (db_user or {}).get("profile_pic"),
        (role_doc or {}).get("profile_picture"),
        (role_doc or {}).get("profile_pic"),
    ]
    chosen = next((str(c).strip() for c in candidates if not is_placeholder_avatar(str(c or ""))), "")
    if not chosen:
        chosen = resolve_default_human_avatar(name or (role_doc or {}).get("name", ""), email, role, gender)

    if email:
        if db_user and (
            is_placeholder_avatar(str(db_user.get("profile_picture") or ""))
            or is_placeholder_avatar(str(db_user.get("profile_pic") or ""))
        ):
            dbm.collection("users").update_one(
                {"email": email},
                {"$set": {"profile_picture": chosen, "profile_pic": chosen}},
            )
        if role == "chef" and role_doc and is_placeholder_avatar(str(role_doc.get("profile_pic") or "")):
            dbm.collection("chefs").update_one({"email": email}, {"$set": {"profile_pic": chosen, "profile_picture": chosen}})
        elif role == "delivery" and role_doc and is_placeholder_avatar(str(role_doc.get("profile_picture") or "")):
            dbm.collection("delivery_partners").update_one({"email": email}, {"$set": {"profile_picture": chosen}})
        elif role == "customer" and role_doc and is_placeholder_avatar(str(role_doc.get("profile_picture") or "")):
            dbm.collection("customers").update_one({"email": email}, {"$set": {"profile_picture": chosen}})
    return chosen


def _ensure_user_id(dbm: DatabaseManager, user_doc: Optional[Dict[str, Any]]) -> str:
    """Ensure every user account has a stable canonical user_id persisted in DB."""
    if not user_doc:
        return ""
    email = str(user_doc.get("email") or "").strip().lower()
    role = str(user_doc.get("role") or "customer").strip().lower()
    uid = str(user_doc.get("user_id") or "").strip()
    if not uid and email:
        uid = resolve_default_user_id(email, role)
        dbm.collection("users").update_one({"email": email}, {"$set": {"user_id": uid}})
        if role == "chef":
            dbm.collection("chefs").update_one({"email": email}, {"$set": {"user_id": uid}})
        elif role == "delivery":
            dbm.collection("delivery_partners").update_one({"email": email}, {"$set": {"user_id": uid}})
        else:
            dbm.collection("customers").update_one({"email": email}, {"$set": {"user_id": uid}})
    return uid


def _parse_bool_flag(val: Any) -> Optional[bool]:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("true", "1", "yes", "available"):
        return True
    if s in ("false", "0", "no", "unavailable", "sold_out", "sold out"):
        return False
    return None


def _normalize_dish_availability(dish_doc: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize dish availability & stock fields cleanly without falsely blocking valid available items."""
    doc = dict(dish_doc)
    pub_flag = _parse_bool_flag(doc.get("published"))
    doc["published"] = True if pub_flag is None else pub_flag

    accept_pre = bool(_parse_bool_flag(doc.get("acceptPreorder")) or False)
    doc["acceptPreorder"] = accept_pre

    raw_avail = _parse_bool_flag(doc.get("available"))
    if raw_avail is None and doc.get("status") is not None:
        raw_avail = _parse_bool_flag(doc.get("status"))

    raw_qty = doc.get("availableQty")
    has_qty = raw_qty is not None and str(raw_qty).strip() != ""
    qty_num: Optional[int] = None
    if has_qty:
        try:
            qty_num = max(0, int(float(raw_qty)))
        except (TypeError, ValueError):
            qty_num = None
            has_qty = False

    if raw_avail is False:
        doc["available"] = False
        doc["availableQty"] = qty_num if qty_num is not None else 0
    elif raw_avail is True:
        doc["available"] = True
        doc["availableQty"] = qty_num if (qty_num is not None and qty_num > 0) else 15
    else:
        if has_qty and qty_num is not None:
            doc["availableQty"] = qty_num
            doc["available"] = (qty_num > 0) or accept_pre
        else:
            doc["availableQty"] = 15
            doc["available"] = True
    return doc


def _find_food_item(dbm: DatabaseManager, raw_id: Any, fallback_name: str = "") -> Optional[Dict[str, Any]]:
    """Locate a dish in food_items matching int/string id or exact fallback name."""
    if raw_id is not None and str(raw_id).strip() != "":
        found = dbm.collection("food_items").find_one({"id": raw_id})
        if found:
            return found
        try:
            int_id = int(str(raw_id).strip())
            found = dbm.collection("food_items").find_one({"id": int_id})
            if found:
                return found
        except (TypeError, ValueError):
            pass
        found = dbm.collection("food_items").find_one({"id": str(raw_id).strip()})
        if found:
            return found
    fname = str(fallback_name or "").strip().lower()
    if fname:
        for d in dbm.collection("food_items").find({}):
            if str(d.get("name") or "").strip().lower() == fname:
                return d
    return None


def _filter_orders_for_chef(dbm: DatabaseManager, user: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return all orders belonging to this Home Chef by email, user_id, kitchen_name, or line items."""
    u_email = str(user.get("email") or "").strip().lower()
    u_id = _ensure_user_id(dbm, user)
    kitchen_name = str(user.get("kitchen_name") or "").strip().lower()
    all_orders = _clean_docs(dbm.collection("orders").find({}))
    if not kitchen_name and not u_email:
        return all_orders
    matched: List[Dict[str, Any]] = []
    for o in all_orders:
        o_em = str(o.get("chef_email") or "").strip().lower()
        o_cid = str(o.get("chef_id") or "").strip()
        o_kn = str(o.get("chefName") or "").strip().lower()
        items_match = any(
            (u_email and str(it.get("chef_email") or "").strip().lower() == u_email)
            or (kitchen_name and str(it.get("chef") or "").strip().lower() == kitchen_name)
            for it in (o.get("items") or [])
        )
        if (
            (u_email and o_em == u_email)
            or (u_id and o_cid == u_id)
            or (kitchen_name and o_kn == kitchen_name)
            or items_match
        ):
            matched.append(o)
    matched.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return matched


def _ensure_admin_and_usernames(dbm: DatabaseManager) -> None:
    """Backfill missing usernames/avatars/user_ids on existing accounts and initialize an Admin account if absent."""
    users_col = dbm.collection("users")
    for u in users_col.find({}):
        email = str(u.get("email") or "").strip().lower()
        if not u.get("username") and email:
            base_un = email.split("@")[0].split(".")[0].lower()
            users_col.update_one({"email": email}, {"$set": {"username": base_un}})
        _ensure_user_id(dbm, u)
        _ensure_persistent_user_avatar(dbm, u)

    for d in dbm.collection("food_items").find({}):
        norm = _normalize_dish_availability(d)
        updates: Dict[str, Any] = {}
        if d.get("published") is None:
            updates["published"] = norm["published"]
        if d.get("available") is None or isinstance(d.get("available"), str):
            updates["available"] = norm["available"]
        if d.get("availableQty") is None or (norm["available"] is True and d.get("availableQty") == 0):
            updates["availableQty"] = norm["availableQty"]
        if updates:
            dbm.collection("food_items").update_one({"id": d["id"]}, {"$set": updates})

    existing_admin = users_col.find_one({"role": "admin"})
    if not existing_admin:
        admin_email = (os.getenv("ADMIN_DEFAULT_EMAIL") or "admin@emeraldheights.in").strip().lower()
        admin_password = os.getenv("ADMIN_DEFAULT_PASSWORD") or "Admin@123"
        admin_username = (os.getenv("ADMIN_DEFAULT_USERNAME") or "admin").strip().lower()
        now = _utc_now_iso()
        users_col.insert_one({
            "username": admin_username,
            "email": admin_email,
            "name": "Emerald Heights Admin",
            "role": "admin",
            "flat_no": "Mgmt-01",
            "block": "Clubhouse",
            "kitchen_name": "",
            "password_hash": generate_password_hash(admin_password),
            "active": True,
            "profile_pic": "",
            "created_at": now,
        })
        logger.info("Initialized missing Admin account: %s (username=%s)", admin_email, admin_username)
    elif existing_admin.get("active") is False:
        # Ensure primary Clubhouse admin isn't inadvertently locked out unless explicitly re-disabled via UI
        if not existing_admin.get("username"):
            users_col.update_one({"email": existing_admin["email"]}, {"$set": {"username": "admin"}})


def _build_food_image_prompt(name: str, category: str = "", diet: str = "", description: str = "") -> str:
    """Build a crisp food-photography prompt tailored to the dish name and description."""
    dish_name = name.strip()
    details = [
        f"Authentic homemade {dish_name}",
        f"({diet} {category})".strip() if (diet or category) else "",
        f"Details: {description.strip()}" if description.strip() else "",
    ]
    base_spec = ", ".join(p for p in details if p)
    groq_key = (os.getenv("GROQ_API_KEY") or "").strip()
    if groq_key:
        try:
            from groq import Groq
            client = Groq(api_key=groq_key)
            resp = client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[{
                    "role": "user",
                    "content": (
                        f"Write a single vivid 35-word food photography image prompt for: {base_spec}. "
                        "Focus purely on plated dish appearance, authentic garnishes, warm natural window light, ceramic plate, "
                        "shallow depth of field. Output only the prompt string."
                    ),
                }],
                temperature=0.4,
                max_tokens=90,
            )
            text = (resp.choices[0].message.content or "").strip().strip('"')
            if text:
                return text
        except Exception as exc:
            logger.debug("Groq prompt enhancement skipped: %s", exc)
    return (
        f"Professional overhead appetizing food photography of freshly cooked {base_spec}, "
        "served warm on an artisanal ceramic plate on a clean dining table, natural soft daylight, "
        "crisp textures, authentic Indian home-kitchen presentation, 4k photorealistic, no text or watermark."
    )


def _http_json_post(url: str, body: Dict[str, Any], headers: Dict[str, str], timeout: int = 45) -> bytes:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _generate_food_image_bytes(prompt: str) -> tuple[bytes, str, str]:
    """Generate dish image bytes via configured AI provider (Gemini, OpenAI, or Hugging Face).

    Returns (image_bytes, extension, provider_name).
    Raises RuntimeError with code='no_provider_configured' if no AI image key is set.
    """
    gemini_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    openai_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    hf_token = (os.getenv("HF_TOKEN") or os.getenv("HUGGINGFACE_API_KEY") or "").strip()

    if not (gemini_key or openai_key or hf_token):
        raise RuntimeError("NO_IMAGE_PROVIDER")

    errors: List[str] = []

    if gemini_key:
        try:
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"imagen-3.0-generate-002:predict?key={gemini_key}"
            )
            raw = _http_json_post(
                url,
                {"instances": [{"prompt": prompt}], "parameters": {"sampleCount": 1, "aspectRatio": "4:3"}},
                {},
            )
            data = json.loads(raw.decode("utf-8"))
            b64 = ((data.get("predictions") or [{}])[0]).get("bytesBase64Encoded")
            if b64:
                return base64.b64decode(b64), "png", "gemini-imagen-3"
        except Exception as exc:
            errors.append(f"Gemini Imagen: {exc}")
        try:
            flash_url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"gemini-2.0-flash-preview-image-generation:generateContent?key={gemini_key}"
            )
            raw = _http_json_post(
                flash_url,
                {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]},
                },
                {},
            )
            data = json.loads(raw.decode("utf-8"))
            parts = (((data.get("candidates") or [{}])[0]).get("content") or {}).get("parts") or []
            for part in parts:
                inline = part.get("inlineData") or part.get("inline_data") or {}
                b64 = inline.get("data")
                if b64:
                    mime = str(inline.get("mimeType") or inline.get("mime_type") or "image/png")
                    ext_val = mime.split("/")[-1].lower()
                    return base64.b64decode(b64), ("jpg" if ext_val == "jpeg" else ext_val), "gemini-2.0-flash-image"
        except Exception as exc:
            errors.append(f"Gemini Flash Image: {exc}")

    if openai_key:
        try:
            raw = _http_json_post(
                "https://api.openai.com/v1/images/generations",
                {"model": "gpt-image-1", "prompt": prompt, "size": "1024x1024"},
                {"Authorization": f"Bearer {openai_key}"},
            )
            data = json.loads(raw.decode("utf-8"))
            b64 = ((data.get("data") or [{}])[0]).get("b64_json")
            if b64:
                return base64.b64decode(b64), "png", "openai-gpt-image-1"
            img_url = ((data.get("data") or [{}])[0]).get("url")
            if img_url:
                with urllib.request.urlopen(img_url, timeout=30) as img_resp:
                    return img_resp.read(), "png", "openai-gpt-image-1"
        except Exception as exc:
            errors.append(f"OpenAI Images: {exc}")

    if hf_token:
        try:
            img_bytes = _http_json_post(
                "https://router.huggingface.co/hf-inference/models/black-forest-labs/FLUX.1-schnell",
                {"inputs": prompt},
                {"Authorization": f"Bearer {hf_token}", "Accept": "image/png"},
                timeout=60,
            )
            if img_bytes and len(img_bytes) > 512:
                return img_bytes, "png", "huggingface-flux"
        except Exception as exc:
            errors.append(f"HuggingFace FLUX: {exc}")

    raise RuntimeError("; ".join(errors) or "AI image generation failed.")


def _save_dish_image_bytes(dish_name: str, raw_bytes: bytes, ext: str = "png") -> str:
    """Persist generated or uploaded dish image under static/uploads/dishes and return its URL path."""
    os.makedirs(DISH_UPLOADS_DIR, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", dish_name.lower()).strip("-") or "dish"
    clean_ext = ext.lower().lstrip(".")
    if clean_ext not in ALLOWED_IMAGE_EXTENSIONS:
        clean_ext = "png"
    filename = f"dish_{slug[:32]}_{uuid.uuid4().hex[:8]}.{clean_ext}"
    abs_path = os.path.join(DISH_UPLOADS_DIR, filename)
    with open(abs_path, "wb") as fh:
        fh.write(raw_bytes)
    return f"/static/uploads/dishes/{filename}"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_doc(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if doc is None:
        return None
    out = dict(doc)
    if "_id" in out:
        out["_id"] = str(out["_id"])
    return out


def _clean_docs(cursor: Any) -> List[Dict[str, Any]]:
    return [_clean_doc(d) for d in cursor if d is not None]


def _parse_order_items(o: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract normalized {name, qty, price} items from an order document."""
    items = o.get("items") or []
    if items:
        parsed: List[Dict[str, Any]] = []
        for it in items:
            qty = max(1, int(it.get("qty", 1)))
            price = int(it.get("price", 0))
            parsed.append({"name": str(it.get("name") or "").strip(), "qty": qty, "price": price})
        return parsed
    summary = str(o.get("itemsSummary") or "")
    out: List[Dict[str, Any]] = []
    if summary:
        parts = [p.strip() for p in summary.split(",") if p.strip()]
        total = int(o.get("total", 0))
        per_part_rev = round(total / max(1, len(parts)))
        for part in parts:
            if "x " in part:
                q_str, dname = part.split("x ", 1)
                try:
                    q_val = max(1, int(q_str.strip()))
                except ValueError:
                    q_val = 1
                out.append({"name": dname.strip(), "qty": q_val, "price": round(per_part_rev / q_val)})
            else:
                out.append({"name": part, "qty": 1, "price": per_part_rev})
    return out


def _doc_date_str(doc: Dict[str, Any], fallback_date: str) -> str:
    raw = str(doc.get("order_date") or doc.get("date") or doc.get("created_at") or "").strip()
    if len(raw) >= 10 and raw[4:5] == "-" and raw[7:8] == "-":
        return raw[:10]
    return fallback_date


def _compute_period_earnings(orders: List[Dict[str, Any]]) -> Dict[str, Any]:
    gross = sum(int(o.get("total", 0)) for o in orders if o.get("status") not in ("Cancelled", "Rejected by Home Chef"))
    comm = sum(
        int(o.get("platform_commission", round(int(o.get("total", 0)) * 0.10)))
        for o in orders
        if o.get("status") not in ("Cancelled", "Rejected by Home Chef")
    )
    active_count = sum(1 for o in orders if o.get("status") not in ("Cancelled", "Rejected by Home Chef"))
    return {
        "total_sales": gross,
        "platform_commission": comm,
        "chef_net_earnings": max(0, gross - comm),
        "commission_rate_pct": 10,
        "orders_count": active_count,
    }


def _compute_calendar_report(
    dbm: DatabaseManager,
    month_str: Optional[str] = None,
    selected_date: Optional[str] = None,
    kitchen_name: str = "",
) -> Dict[str, Any]:
    """Compute daily calendar grid, selected day orders/items, and Daily/Weekly/Monthly summaries."""
    now_dt = datetime.now(timezone.utc)
    today_str = now_dt.strftime("%Y-%m-%d")
    if not month_str or not re.match(r"^\d{4}-\d{2}$", month_str):
        month_str = now_dt.strftime("%Y-%m")
    if not selected_date or not re.match(r"^\d{4}-\d{2}-\d{2}$", selected_date):
        selected_date = today_str if today_str.startswith(month_str) else f"{month_str}-01"

    year, month = int(month_str[:4]), int(month_str[5:7])
    days_in_month = cal_mod.monthrange(year, month)[1]
    first_weekday = cal_mod.monthrange(year, month)[0]  # 0=Mon .. 6=Sun

    all_orders = _clean_docs(dbm.collection("orders").find({}))
    scoped_orders = [
        o for o in all_orders
        if not kitchen_name or o.get("chefName") == kitchen_name
    ]

    by_date: Dict[str, List[Dict[str, Any]]] = {}
    for o in scoped_orders:
        dstr = _doc_date_str(o, today_str)
        by_date.setdefault(dstr, []).append(o)

    day_cells: List[Dict[str, Any]] = []
    for day_num in range(1, days_in_month + 1):
        dstr = f"{month_str}-{day_num:02d}"
        d_orders = by_date.get(dstr, [])
        metrics = _compute_period_earnings(d_orders)
        day_cells.append({
            "date": dstr,
            "day": day_num,
            "orders_count": metrics["orders_count"],
            "total_sales": metrics["total_sales"],
            "chef_net_earnings": metrics["chef_net_earnings"],
        })

    selected_orders = by_date.get(selected_date, [])
    selected_summary = _compute_period_earnings(selected_orders)
    item_sales_map: Dict[str, Dict[str, Any]] = {}
    for o in selected_orders:
        if o.get("status") in ("Cancelled", "Rejected by Home Chef"):
            continue
        for it in _parse_order_items(o):
            name = it["name"] or "Homemade Dish"
            entry = item_sales_map.setdefault(name, {"dish_name": name, "qty": 0, "revenue": 0})
            entry["qty"] += it["qty"]
            entry["revenue"] += it["qty"] * (it["price"] or 0)
    selected_day_item_sales = sorted(item_sales_map.values(), key=lambda x: (-x["revenue"], -x["qty"]))

    try:
        sel_dt = datetime.strptime(selected_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        sel_dt = now_dt
    week_start_str = (sel_dt - timedelta(days=6)).strftime("%Y-%m-%d")

    weekly_orders = [
        o for o in scoped_orders
        if week_start_str <= _doc_date_str(o, today_str) <= selected_date
    ]
    monthly_orders = [
        o for o in scoped_orders
        if _doc_date_str(o, today_str).startswith(month_str)
    ]

    return {
        "month": month_str,
        "month_label": datetime(year, month, 1).strftime("%B %Y"),
        "first_weekday": first_weekday,
        "selected_date": selected_date,
        "days": day_cells,
        "selected_day_summary": selected_summary,
        "selected_day_orders": selected_orders,
        "selected_day_item_sales": selected_day_item_sales,
        "period_summaries": {
            "daily": _compute_period_earnings(by_date.get(today_str, [])),
            "weekly": _compute_period_earnings(weekly_orders),
            "monthly": _compute_period_earnings(monthly_orders),
        },
    }


def _compute_dish_sales_metrics(
    dishes: List[Dict[str, Any]],
    all_orders: List[Dict[str, Any]],
    waste_docs: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Compute actual item-level prepared, sold, remaining, waste, sales %, unsold %, and revenue."""
    now_dt = datetime.now(timezone.utc)
    today_str = now_dt.strftime("%Y-%m-%d")
    week_start_str = (now_dt - timedelta(days=6)).strftime("%Y-%m-%d")

    dish_price_map = {str(d.get("name") or ""): int(d.get("price", 0)) for d in dishes if d.get("name")}
    dish_id_map = {d.get("id"): d for d in dishes if d.get("id") is not None}

    sold_by_id: Dict[Any, int] = {}
    rev_by_id: Dict[Any, int] = {}
    sold_by_name: Dict[str, int] = {}
    rev_by_name: Dict[str, int] = {}
    daily_sold_by_name: Dict[str, int] = {}
    weekly_sold_by_name: Dict[str, int] = {}

    for o in all_orders:
        if o.get("status") in ("Cancelled", "Rejected by Home Chef"):
            continue
        odate = _doc_date_str(o, today_str)
        is_today = odate == today_str
        is_week = week_start_str <= odate <= today_str
        for it in _parse_order_items(o):
            did = it.get("id")
            dname = str(it.get("name") or "").strip()
            qty = int(it.get("qty", 1) or 0)
            unit_price = int(it.get("price") or dish_price_map.get(dname, 0) or (dish_id_map.get(did, {}).get("price", 0) if did in dish_id_map else 0))
            rev = qty * unit_price
            if did is not None:
                sold_by_id[did] = sold_by_id.get(did, 0) + qty
                rev_by_id[did] = rev_by_id.get(did, 0) + rev
            if dname:
                sold_by_name[dname] = sold_by_name.get(dname, 0) + qty
                rev_by_name[dname] = rev_by_name.get(dname, 0) + rev
                if is_today:
                    daily_sold_by_name[dname] = daily_sold_by_name.get(dname, 0) + qty
                if is_week:
                    weekly_sold_by_name[dname] = weekly_sold_by_name.get(dname, 0) + qty

    waste_by_name: Dict[str, int] = {}
    for w in waste_docs:
        wname = str(w.get("dish_name") or "").strip()
        if wname:
            waste_by_name[wname] = waste_by_name.get(wname, 0) + int(w.get("leftover_qty", 0) or 0)

    items_perf: List[Dict[str, Any]] = []
    tot_prepared = 0
    tot_sold = 0
    tot_remaining = 0
    tot_discarded = 0
    tot_revenue = 0

    for d in dishes:
        did = d.get("id")
        dname = str(d.get("name") or "").strip()
        sold_qty = sold_by_id.get(did, 0) if (did in sold_by_id) else sold_by_name.get(dname, 0)
        revenue = rev_by_id.get(did, 0) if (did in rev_by_id) else rev_by_name.get(dname, 0)
        remaining_qty = max(0, int(d.get("availableQty", 0) or 0))
        confirmed_waste = waste_by_name.get(dname, 0)
        batch_base = int(d.get("maxDailyQty") or 0)
        prepared_qty = max(sold_qty + remaining_qty + confirmed_waste, batch_base)

        sales_pct = round((sold_qty / prepared_qty) * 100, 1) if prepared_qty > 0 else 0.0
        unsold_pct = round((remaining_qty / prepared_qty) * 100, 1) if prepared_qty > 0 else 0.0

        if sold_qty > 0 and sales_pct >= 65.0:
            perf_status = "High Sales"
        elif sold_qty > 0 and sales_pct >= 30.0:
            perf_status = "Medium Sales"
        else:
            perf_status = "Low Sales"

        is_healthy = bool(d.get("is_healthy", False))
        display_cat = str(d.get("healthy_subcategory") or d.get("category") or "Normal Food")

        items_perf.append({
            "dish_id": did,
            "dish_name": dname,
            "category": str(d.get("category") or "Breakfast"),
            "display_category": display_cat,
            "food_type": "Healthy" if is_healthy else "Normal",
            "is_healthy": is_healthy,
            "healthy_subcategory": str(d.get("healthy_subcategory") or ""),
            "chef": str(d.get("chef") or ""),
            "price": int(d.get("price", 0) or 0),
            "published": bool(d.get("published", True)),
            "available": bool(d.get("available", remaining_qty > 0)),
            "prepared_qty": prepared_qty,
            "sold_qty": sold_qty,
            "daily_sold_qty": daily_sold_by_name.get(dname, 0),
            "weekly_sold_qty": weekly_sold_by_name.get(dname, 0),
            "remaining_qty": remaining_qty,
            "discarded_qty": confirmed_waste,
            "sales_pct": sales_pct,
            "unsold_pct": unsold_pct,
            "revenue": revenue,
            "performance_status": perf_status,
            "created_date": _doc_date_str(d, today_str),
        })

        tot_prepared += prepared_qty
        tot_sold += sold_qty
        tot_remaining += remaining_qty
        tot_discarded += confirmed_waste
        tot_revenue += revenue

    high_selling = sorted([x for x in items_perf if x["performance_status"] == "High Sales"], key=lambda x: (-x["sold_qty"], -x["revenue"]))
    low_selling = sorted([x for x in items_perf if x["performance_status"] == "Low Sales"], key=lambda x: (x["sales_pct"], x["sold_qty"]))

    overall_sales_pct = round((tot_sold / tot_prepared) * 100, 1) if tot_prepared > 0 else 0.0
    overall_unsold_pct = round((tot_remaining / tot_prepared) * 100, 1) if tot_prepared > 0 else 0.0

    return {
        "food_performance": items_perf,
        "high_selling_foods": high_selling,
        "low_selling_foods": low_selling,
        "totals": {
            "total_prepared": tot_prepared,
            "total_sold": tot_sold,
            "total_remaining": tot_remaining,
            "total_discarded_waste": tot_discarded,
            "total_revenue": tot_revenue,
            "sales_pct": overall_sales_pct,
            "unsold_pct": overall_unsold_pct,
        },
    }


def _compute_chef_insights(dbm: DatabaseManager, kitchen_name: str = "") -> Dict[str, Any]:
    """Compute daily/weekly/monthly earnings, actual dish sales %, waste vs remaining stock, and demand."""
    now_dt = datetime.now(timezone.utc)
    today_str = now_dt.strftime("%Y-%m-%d")
    week_start_str = (now_dt - timedelta(days=6)).strftime("%Y-%m-%d")
    month_str = now_dt.strftime("%Y-%m")

    all_orders = list(dbm.collection("orders").find({}))
    chef_orders = [
        o for o in all_orders
        if not kitchen_name or o.get("chefName") == kitchen_name
    ]
    active_chef_orders = [
        o for o in chef_orders
        if o.get("status") not in ("Cancelled", "Rejected by Home Chef")
    ]

    today_orders = [o for o in active_chef_orders if _doc_date_str(o, today_str) == today_str]
    week_orders = [o for o in active_chef_orders if week_start_str <= _doc_date_str(o, today_str) <= today_str]
    month_orders = [o for o in active_chef_orders if _doc_date_str(o, today_str).startswith(month_str)]

    overall_earnings = _compute_period_earnings(active_chef_orders)
    today_earnings = _compute_period_earnings(today_orders)
    weekly_earnings = _compute_period_earnings(week_orders)
    monthly_earnings = _compute_period_earnings(month_orders)

    dishes = list(dbm.collection("food_items").find({}))
    if kitchen_name:
        dishes = [d for d in dishes if d.get("chef") == kitchen_name]

    waste_docs = list(dbm.collection("food_waste_records").find({}))
    if kitchen_name:
        scoped_waste = [w for w in waste_docs if w.get("chef_name") == kitchen_name]
    else:
        scoped_waste = waste_docs

    perf_bundle = _compute_dish_sales_metrics(dishes, active_chef_orders, scoped_waste)
    perf_items = perf_bundle["food_performance"]
    totals = perf_bundle["totals"]

    demand_predictions = []
    for item in perf_items:
        sold_qty = item["sold_qty"]
        max_cap = item["prepared_qty"]
        recommended_prep = sold_qty if sold_qty > 0 else item["remaining_qty"]
        demand_predictions.append({
            "dish_id": item["dish_id"],
            "dish_name": item["dish_name"],
            "historical_orders": sold_qty,
            "current_ready_qty": item["remaining_qty"],
            "max_daily_qty": max_cap,
            "predicted_demand": sold_qty,
            "recommended_max_daily_qty": recommended_prep,
            "revenue": item["revenue"],
            "sales_pct": item["sales_pct"],
            "trend": item["performance_status"],
        })

    top_revenue_items = sorted(
        [
            {
                "dish_name": item["dish_name"],
                "qty_sold": item["sold_qty"],
                "revenue": item["revenue"],
                "sales_pct": item["sales_pct"],
                "performance_status": item["performance_status"],
            }
            for item in perf_items
        ],
        key=lambda x: (-x["revenue"], -x["qty_sold"]),
    )[:8]

    return {
        "daily_earnings": {
            "total_sales": overall_earnings["total_sales"],
            "platform_commission": overall_earnings["platform_commission"],
            "chef_net_earnings": overall_earnings["chef_net_earnings"],
            "commission_rate_pct": 10,
            "orders_count": overall_earnings["orders_count"],
            "today_sales": today_earnings["total_sales"],
            "today_orders_count": today_earnings["orders_count"],
        },
        "weekly_earnings": weekly_earnings,
        "monthly_earnings": monthly_earnings,
        "top_revenue_items": top_revenue_items,
        "food_performance": perf_items,
        "high_selling_foods": perf_bundle["high_selling_foods"],
        "low_selling_foods": perf_bundle["low_selling_foods"],
        "waste_summary": {
            "total_prepared": totals["total_prepared"],
            "total_sold": totals["total_sold"],
            "total_remaining": totals["total_remaining"],
            "total_leftover": totals["total_discarded_waste"],
            "sales_pct": totals["sales_pct"],
            "unsold_pct": totals["unsold_pct"],
            "waste_pct": round((totals["total_discarded_waste"] / totals["total_prepared"]) * 100, 1) if totals["total_prepared"] else 0.0,
            "efficiency_pct": totals["sales_pct"],
        },
        "demand_prediction": demand_predictions,
    }


def _compute_delivery_insights(dbm: DatabaseManager, partner_email: str = "") -> Dict[str, Any]:
    """Compute delivery partner order queues, transparent charges/commission, daily/weekly/monthly earnings, and ratings."""
    now_dt = datetime.now(timezone.utc)
    today_str = now_dt.strftime("%Y-%m-%d")
    week_start_str = (now_dt - timedelta(days=6)).strftime("%Y-%m-%d")
    month_str = now_dt.strftime("%Y-%m")

    all_orders = _clean_docs(dbm.collection("orders").find({}))
    dispatch_statuses = {
        "Order Accepted by Home Chef",
        "Food Preparation Started",
        "Food Ready for Delivery",
        "Delivery Partner Assigned",
        "Picked Up",
        "Out for Delivery",
        "Delivered",
        "Order Delivered",
    }
    relevant_orders = [
        o for o in all_orders
        if o.get("status") in dispatch_statuses
        and (
            not partner_email
            or not o.get("deliveryPartnerEmail")
            or o.get("deliveryPartnerEmail") == partner_email
            or o.get("status") in ("Order Accepted by Home Chef", "Food Preparation Started", "Food Ready for Delivery")
        )
    ]

    pending_cnt = sum(1 for o in relevant_orders if o.get("status") in ("Order Accepted by Home Chef", "Food Preparation Started", "Food Ready for Delivery"))
    accepted_cnt = sum(1 for o in relevant_orders if o.get("status") == "Delivery Partner Assigned")
    picked_up_cnt = sum(1 for o in relevant_orders if o.get("status") in ("Picked Up", "Out for Delivery"))
    delivered_orders = [o for o in relevant_orders if o.get("status") in ("Delivered", "Order Delivered")]

    def _charge(o: Dict[str, Any]) -> int:
        return int(o.get("delivery_charge", 25))

    def _comm(o: Dict[str, Any]) -> int:
        if o.get("delivery_commission") is not None:
            return int(o["delivery_commission"])
        pct = int(o.get("delivery_commission_pct", 80))
        return round(_charge(o) * pct / 100)

    def _sum_delivery(olist: List[Dict[str, Any]]) -> Dict[str, Any]:
        tot_charges = sum(_charge(o) for o in olist)
        tot_comm = sum(_comm(o) for o in olist)
        return {
            "completed_count": len(olist),
            "total_delivery_charges": tot_charges,
            "total_commission": tot_comm,
            "platform_share": max(0, tot_charges - tot_comm),
        }

    today_del = [o for o in delivered_orders if _doc_date_str(o, today_str) == today_str]
    week_del = [o for o in delivered_orders if week_start_str <= _doc_date_str(o, today_str) <= today_str]
    month_del = [o for o in delivered_orders if _doc_date_str(o, today_str).startswith(month_str)]

    charges_breakdown = [
        {
            "order_id": o.get("id"),
            "customer_name": o.get("customerName"),
            "customer_flat": o.get("customerFlat"),
            "status": o.get("status"),
            "order_amount": int(o.get("total", 0)),
            "delivery_charge": _charge(o),
            "commission_pct": int(o.get("delivery_commission_pct", 80)),
            "commission_earned": _comm(o),
            "platform_share": max(0, _charge(o) - _comm(o)),
            "order_date": _doc_date_str(o, today_str),
        }
        for o in relevant_orders
    ]

    all_reviews = _clean_docs(dbm.collection("reviews").find({}))
    delivery_reviews = [
        r for r in all_reviews
        if (r.get("delivery_rating") is not None or r.get("delivery_comment"))
        and (not partner_email or not r.get("delivery_partner_email") or r.get("delivery_partner_email") == partner_email)
    ]
    avg_del_rating = (
        round(sum(float(r.get("delivery_rating", r.get("rating", 5.0))) for r in delivery_reviews) / len(delivery_reviews), 2)
        if delivery_reviews
        else 0.0
    )

    return {
        "counts": {
            "pending": pending_cnt,
            "accepted": accepted_cnt,
            "picked_up": picked_up_cnt,
            "delivered": len(delivered_orders),
            "total_assigned": len(relevant_orders),
        },
        "overall_earnings": _sum_delivery(delivered_orders),
        "daily_earnings": _sum_delivery(today_del),
        "weekly_earnings": _sum_delivery(week_del),
        "monthly_earnings": _sum_delivery(month_del),
        "charges_breakdown": charges_breakdown,
        "delivery_reviews": delivery_reviews,
        "average_delivery_rating": avg_del_rating,
    }


def _compute_delivery_calendar_report(
    dbm: DatabaseManager,
    month_str: Optional[str] = None,
    selected_date: Optional[str] = None,
    partner_email: str = "",
) -> Dict[str, Any]:
    """Compute calendar-based completed deliveries & commission earnings report for Delivery Partners."""
    now_dt = datetime.now(timezone.utc)
    today_str = now_dt.strftime("%Y-%m-%d")
    if not month_str or not re.match(r"^\d{4}-\d{2}$", month_str):
        month_str = now_dt.strftime("%Y-%m")
    if not selected_date or not re.match(r"^\d{4}-\d{2}-\d{2}$", selected_date):
        selected_date = today_str if today_str.startswith(month_str) else f"{month_str}-01"

    year, month = int(month_str[:4]), int(month_str[5:7])
    days_in_month = cal_mod.monthrange(year, month)[1]
    first_weekday = cal_mod.monthrange(year, month)[0]

    all_orders = _clean_docs(dbm.collection("orders").find({}))
    completed = [
        o for o in all_orders
        if o.get("status") in ("Delivered", "Order Delivered")
        and (not partner_email or not o.get("deliveryPartnerEmail") or o.get("deliveryPartnerEmail") == partner_email)
    ]

    by_date: Dict[str, List[Dict[str, Any]]] = {}
    for o in completed:
        dstr = _doc_date_str(o, today_str)
        by_date.setdefault(dstr, []).append(o)

    def _calc(olist: List[Dict[str, Any]]) -> Dict[str, Any]:
        tot_chg = sum(int(x.get("delivery_charge", 25)) for x in olist)
        tot_com = sum(int(x.get("delivery_commission", round(int(x.get("delivery_charge", 25)) * int(x.get("delivery_commission_pct", 80)) / 100))) for x in olist)
        return {
            "orders_count": len(olist),
            "total_sales": tot_com,
            "total_delivery_charges": tot_chg,
            "total_commission": tot_com,
        }

    day_cells: List[Dict[str, Any]] = []
    for day_num in range(1, days_in_month + 1):
        dstr = f"{month_str}-{day_num:02d}"
        m = _calc(by_date.get(dstr, []))
        day_cells.append({
            "date": dstr,
            "day": day_num,
            "orders_count": m["orders_count"],
            "total_sales": m["total_commission"],
            "total_delivery_charges": m["total_delivery_charges"],
            "total_commission": m["total_commission"],
        })

    sel_orders = by_date.get(selected_date, [])
    sel_sum = _calc(sel_orders)

    try:
        sel_dt = datetime.strptime(selected_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        sel_dt = now_dt
    week_start_str = (sel_dt - timedelta(days=6)).strftime("%Y-%m-%d")
    weekly_orders = [o for o in completed if week_start_str <= _doc_date_str(o, today_str) <= selected_date]
    monthly_orders = [o for o in completed if _doc_date_str(o, today_str).startswith(month_str)]

    return {
        "month": month_str,
        "month_label": datetime(year, month, 1).strftime("%B %Y"),
        "first_weekday": first_weekday,
        "selected_date": selected_date,
        "days": day_cells,
        "selected_day_summary": sel_sum,
        "selected_day_orders": sel_orders,
        "selected_day_item_sales": [],
        "period_summaries": {
            "daily": _calc(by_date.get(today_str, [])),
            "weekly": _calc(weekly_orders),
            "monthly": _calc(monthly_orders),
        },
    }


def _ensure_subscription_plans(dbm: DatabaseManager) -> None:
    """Ensure Weekly and Monthly chef subscription plan documents exist without inventing prices."""
    col = dbm.collection("subscription_plans")
    defaults = [
        {
            "package_id": "weekly",
            "package_name": "Weekly Plan",
            "duration_days": 7,
            "price": None,
            "benefits": [
                "Active storefront listing on Community Food Menu for 7 days",
                "Real-time customer order approvals & 7-stage preparation tracking",
                "Zero-waste batch tracking & daily demand forecasting insights",
            ],
            "updated_at": _utc_now_iso(),
        },
        {
            "package_id": "monthly",
            "package_name": "Monthly Plan",
            "duration_days": 30,
            "price": None,
            "benefits": [
                "30-day uninterrupted Home Chef storefront & hybrid pre-orders",
                "Featured eligibility in Today's Specials & festival collections",
                "Full monthly revenue, waste prevention & calendar analytics",
            ],
            "updated_at": _utc_now_iso(),
        },
    ]
    for plan in defaults:
        if not col.find_one({"package_id": plan["package_id"]}):
            col.insert_one(plan)


def _parse_iso_dt(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _enrich_chef_subscription(sub: Dict[str, Any], dbm: Optional[DatabaseManager] = None) -> Dict[str, Any]:
    """Compute remaining days, real-time status (Active / Expiring Soon / Expired / Pending Payment), and expiry notice."""
    out = _clean_doc(sub) or {}
    now = datetime.now(timezone.utc)
    pay_status = out.get("payment_status", "Pending Payment")
    start_dt = _parse_iso_dt(out.get("start_date"))
    expiry_dt = _parse_iso_dt(out.get("expiry_date"))

    remaining_days = 0
    if pay_status != "Paid":
        status = "Pending Payment"
    elif expiry_dt:
        delta_sec = (expiry_dt - now).total_seconds()
        if delta_sec <= 0:
            status = "Expired"
            remaining_days = 0
        else:
            remaining_days = max(1, math.ceil(delta_sec / 86400))
            status = "Expiring Soon" if remaining_days <= 2 else "Active"
            if status == "Expiring Soon" and dbm is not None and not out.get("expiry_notified"):
                dbm.collection("notifications").insert_one({
                    "role": "chef",
                    "recipient_email": out.get("chef_email") or out.get("chef_id", ""),
                    "title": f"{out.get('package_name', 'Chef Subscription')} Expiring Soon",
                    "message": (
                        f"Your {out.get('package_name')} expires in {remaining_days} day(s) "
                        f"on {expiry_dt.strftime('%Y-%m-%d')}. Renew to avoid menu interruption."
                    ),
                    "read": False,
                    "created_at": _utc_now_iso(),
                })
                dbm.collection("chef_subscriptions").update_one(
                    {"subscription_id": out.get("subscription_id")},
                    {"$set": {"expiry_notified": True}},
                )
                out["expiry_notified"] = True
    else:
        status = "Pending Payment"

    if out.get("subscription_status") != status and dbm is not None and out.get("subscription_id"):
        dbm.collection("chef_subscriptions").update_one(
            {"subscription_id": out["subscription_id"]},
            {"$set": {"subscription_status": status}},
        )

    out["subscription_status"] = status
    out["remaining_days"] = remaining_days
    out["start_date_fmt"] = start_dt.strftime("%Y-%m-%d") if start_dt else "—"
    out["expiry_date_fmt"] = expiry_dt.strftime("%Y-%m-%d") if expiry_dt else "—"
    return out


def _compute_admin_insights(dbm: DatabaseManager) -> Dict[str, Any]:
    """Compute live MongoDB-backed admin analytics across all modules, revenue, and subscriptions."""
    all_orders = list(dbm.collection("orders").find({}))
    all_dishes = list(dbm.collection("food_items").find({}))
    all_chefs = list(dbm.collection("chefs").find({}))
    all_users = list(dbm.collection("users").find({}, {"password_hash": 0}))
    all_reviews = list(dbm.collection("reviews").find({}))
    all_waste = list(dbm.collection("food_waste_records").find({}))
    all_customers = list(dbm.collection("customers").find({}))
    del_partners = _clean_docs(dbm.collection("delivery_partners").find({}))
    raw_chef_subs = list(dbm.collection("chef_subscriptions").find({}))
    chef_subs = [_enrich_chef_subscription(s, dbm) for s in raw_chef_subs]

    now = datetime.now(timezone.utc)
    today_key = now.strftime("%Y-%m-%d")
    week_cutoff = now - timedelta(days=7)
    month_cutoff = now - timedelta(days=30)

    order_revenue = sum(int(o.get("total", 0)) for o in all_orders)
    commission_revenue = sum(
        int(o.get("platform_commission", round(int(o.get("total", 0)) * 0.10)))
        for o in all_orders
    )
    chef_earnings_total = sum(
        int(o.get("chef_net_earning", int(o.get("total", 0)) - int(o.get("platform_commission", round(int(o.get("total", 0)) * 0.10)))))
        for o in all_orders
        if o.get("status") not in ("Cancelled", "Rejected by Home Chef")
    )
    bulk_revenue = sum(int(o.get("total", 0)) for o in all_orders if o.get("order_type") == "bulk")
    special_revenue = sum(int(o.get("total", 0)) for o in all_orders if o.get("order_type") == "special")

    cust_sub_revenue = sum(
        int((c.get("active_subscription") or {}).get("price", 0))
        for c in all_customers
        if c.get("active_subscription")
    )
    paid_chef_subs = [s for s in chef_subs if s.get("payment_status") == "Paid"]
    chef_sub_revenue = sum(int(s.get("amount") or 0) for s in paid_chef_subs)
    sub_revenue = cust_sub_revenue + chef_sub_revenue

    pending_orders = sum(1 for o in all_orders if o.get("status") not in ("Delivered", "Order Delivered", "Cancelled", "Rejected by Home Chef"))
    accepted_orders = sum(
        1 for o in all_orders
        if o.get("status") in (
            "Order Accepted by Home Chef",
            "Food Preparation Started",
            "Food Ready for Delivery",
            "Delivery Partner Assigned",
            "Picked Up",
            "Out for Delivery",
            "Delivered",
            "Order Delivered",
        )
    )
    rejected_orders = sum(1 for o in all_orders if o.get("status") == "Rejected by Home Chef")
    completed_orders = sum(1 for o in all_orders if o.get("status") in ("Delivered", "Order Delivered"))
    cancelled_orders = sum(1 for o in all_orders if o.get("status") in ("Cancelled", "Rejected by Home Chef"))

    # Customer Analytics
    cust_users = [u for u in all_users if u.get("role") == "customer"]
    active_cust_count = sum(1 for u in cust_users if u.get("active", True) is not False)
    inactive_cust_count = max(0, len(cust_users) - active_cust_count)

    growth_buckets: Dict[str, int] = {}
    for u in cust_users or all_customers:
        dt = _parse_iso_dt(u.get("created_at")) or now
        key = dt.strftime("%Y-%m-%d")
        growth_buckets[key] = growth_buckets.get(key, 0) + 1
    growth_labels = sorted(growth_buckets.keys())
    running = 0
    growth_counts: List[int] = []
    for lbl in growth_labels:
        running += growth_buckets[lbl]
        growth_counts.append(running)

    cust_order_counts: Dict[str, int] = {str(c.get("email") or c.get("name")): 0 for c in all_customers}
    for o in all_orders:
        ck = str(o.get("customerEmail") or o.get("customerName") or "Resident")
        cust_order_counts[ck] = cust_order_counts.get(ck, 0) + 1
    freq_bins = {"0 Orders": 0, "1 Order": 0, "2 Orders": 0, "3+ Orders": 0}
    for cnt in cust_order_counts.values():
        if cnt == 0:
            freq_bins["0 Orders"] += 1
        elif cnt == 1:
            freq_bins["1 Order"] += 1
        elif cnt == 2:
            freq_bins["2 Orders"] += 1
        else:
            freq_bins["3+ Orders"] += 1

    cust_order_stats: Dict[str, Dict[str, Any]] = {}
    for c in all_customers:
        ek = str(c.get("email") or c.get("name") or "").lower()
        cust_order_stats[ek] = {"orders": 0, "spent": 0, "last_order": ""}
    for o in all_orders:
        ek = str(o.get("customerEmail") or o.get("customerName") or "resident").lower()
        st_rec = cust_order_stats.setdefault(ek, {"orders": 0, "spent": 0, "last_order": ""})
        st_rec["orders"] += 1
        st_rec["spent"] += int(o.get("total", 0))
        odt_s = _doc_date_str(o, today_key)
        if odt_s > st_rec["last_order"]:
            st_rec["last_order"] = odt_s

    cust_user_active = {str(u.get("email") or "").lower(): u.get("active", True) for u in cust_users}
    customer_details: List[Dict[str, Any]] = []
    for c in all_customers:
        ek = str(c.get("email") or "").lower()
        ost = cust_order_stats.get(ek, {"orders": 0, "spent": 0, "last_order": ""})
        sub_obj = c.get("active_subscription") or {}
        customer_details.append({
            "name": c.get("name", "Resident"),
            "email": c.get("email", ""),
            "flat_no": c.get("flat_no", ""),
            "block": c.get("block", ""),
            "phone": c.get("phone", "—"),
            "wallet_balance": int(c.get("wallet_balance", 2000)),
            "active_plan": sub_obj.get("name") or "Regular",
            "active_plan_price": int(sub_obj.get("price", 0)) if sub_obj else 0,
            "orders_count": ost["orders"],
            "total_spent": ost["spent"],
            "last_order_date": ost["last_order"] or "—",
            "active": cust_user_active.get(ek, True) is not False,
        })

    # Home Chef Analytics
    chef_stats: Dict[str, Dict[str, Any]] = {}
    for ch in all_chefs:
        kname = ch.get("kitchen_name") or ch.get("name")
        chef_stats[kname] = {
            "kitchen_name": kname,
            "name": ch.get("name"),
            "email": ch.get("email"),
            "flat_no": ch.get("flat_no"),
            "specialty": ch.get("specialty", "Homemade Meals"),
            "rating": ch.get("rating", 4.8),
            "availability_status": ch.get("availability_status", "available"),
            "approval_status": ch.get("approval_status", "approved"),
            "orders_count": 0,
            "total_sales": 0,
            "net_earnings": 0,
            "commission_generated": 0,
            "available_dishes_count": 0,
            "dishes_total_count": 0,
        }
    for d in all_dishes:
        kname = d.get("chef")
        if kname in chef_stats:
            chef_stats[kname]["dishes_total_count"] += 1
            if d.get("available", int(d.get("availableQty", 0)) > 0 or bool(d.get("acceptPreorder"))):
                chef_stats[kname]["available_dishes_count"] += 1

    for o in all_orders:
        kname = o.get("chefName", "")
        if not kname:
            continue
        if kname not in chef_stats:
            chef_stats[kname] = {
                "kitchen_name": kname,
                "name": kname,
                "email": "",
                "flat_no": o.get("pickupFlat", ""),
                "rating": 4.8,
                "availability_status": "available",
                "approval_status": "approved",
                "orders_count": 0,
                "total_sales": 0,
                "net_earnings": 0,
                "commission_generated": 0,
                "available_dishes_count": 0,
            }
        tot = int(o.get("total", 0))
        comm = int(o.get("platform_commission", round(tot * 0.10)))
        net = int(o.get("chef_net_earning", tot - comm))
        chef_stats[kname]["orders_count"] += 1
        chef_stats[kname]["total_sales"] += tot
        chef_stats[kname]["net_earnings"] += net
        chef_stats[kname]["commission_generated"] += comm

    best_chefs = sorted(chef_stats.values(), key=lambda x: (x["total_sales"], x["orders_count"]), reverse=True)
    user_active_map = {u["email"]: u.get("active", True) for u in all_users}
    inactive_chefs = [
        c for c in chef_stats.values()
        if c["availability_status"] == "unavailable"
        or user_active_map.get(c["email"], True) is False
        or c["orders_count"] == 0
    ]
    approved_chefs_count = sum(1 for c in chef_stats.values() if c.get("approval_status", "approved") == "approved")
    pending_chefs_count = sum(1 for c in chef_stats.values() if c.get("approval_status") == "pending")
    pending_chef_order_approvals = sum(1 for o in all_orders if o.get("status") == "Order Placed")

    # Food Analytics
    item_totals: Dict[str, Dict[str, Any]] = {}
    for o in all_orders:
        for it in o.get("items") or []:
            nm = it.get("name", "Dish")
            qty = int(it.get("qty", 1))
            rev = qty * int(it.get("price", 0))
            entry = item_totals.setdefault(nm, {"name": nm, "qty": 0, "revenue": 0})
            entry["qty"] += qty
            entry["revenue"] += rev
    most_ordered_items = sorted(item_totals.values(), key=lambda x: x["qty"], reverse=True)

    available_dishes = [d for d in all_dishes if d.get("available", int(d.get("availableQty", 0)) > 0 or bool(d.get("acceptPreorder")))]
    unavailable_dishes = [d for d in all_dishes if d not in available_dishes]
    preorder_dishes = [d for d in all_dishes if bool(d.get("acceptPreorder"))]

    cat_counts: Dict[str, int] = {}
    veg_count = 0
    non_veg_count = 0
    for d in all_dishes:
        cat = str(d.get("category") or "Other")
        cat_counts[cat] = cat_counts.get(cat, 0) + 1
        if str(d.get("diet") or "Veg").lower() == "non-veg":
            non_veg_count += 1
        else:
            veg_count += 1

    # Food wastage & actual dish performance metrics
    perf_bundle = _compute_dish_sales_metrics(all_dishes, all_orders, all_waste)
    perf_totals = perf_bundle["totals"]
    tot_prepared = perf_totals["total_prepared"]
    tot_sold = perf_totals["total_sold"]
    tot_leftover = perf_totals["total_discarded_waste"]
    waste_pct = round((tot_leftover / tot_prepared) * 100, 1) if tot_prepared > 0 else 0.0
    published_dishes_cnt = sum(1 for d in all_dishes if d.get("published", True) is True)
    unpublished_dishes_cnt = max(0, len(all_dishes) - published_dishes_cnt)
    healthy_dishes_cnt = sum(1 for d in all_dishes if bool(d.get("is_healthy", False)))
    normal_dishes_cnt = max(0, len(all_dishes) - healthy_dishes_cnt)

    # Satisfaction & Rating Histogram
    food_reviews = [
        r for r in all_reviews
        if (r.get("food_rating") is not None or (r.get("comment") and str(r.get("comment")).strip()))
    ]
    avg_rating = (
        round(sum(float(r.get("food_rating", r.get("rating", 5.0))) for r in food_reviews) / len(food_reviews), 2)
        if food_reviews
        else 0.0
    )
    delivery_reviews = [
        _clean_doc(r) for r in all_reviews
        if r.get("delivery_rating") is not None or r.get("delivery_comment")
    ]
    avg_del_rating = (
        round(sum(float(r.get("delivery_rating", r.get("rating", 5.0))) for r in delivery_reviews) / len(delivery_reviews), 2)
        if delivery_reviews
        else 0.0
    )
    food_stars = [0, 0, 0, 0, 0]
    del_stars = [0, 0, 0, 0, 0]
    for r in all_reviews:
        fr = max(1, min(5, round(float(r.get("rating", 5)))))
        food_stars[fr - 1] += 1
        if r.get("delivery_rating") is not None:
            dr = max(1, min(5, round(float(r.get("delivery_rating", 5)))))
            del_stars[dr - 1] += 1

    # Delivery Analytics
    delivered_all = [o for o in all_orders if o.get("status") in ("Delivered", "Order Delivered")]
    picked_up_all = [o for o in all_orders if o.get("status") in ("Picked Up", "Out for Delivery")]
    tot_del_charges = sum(int(o.get("delivery_charge", 25)) for o in delivered_all)
    tot_del_comm = sum(int(o.get("delivery_commission", round(int(o.get("delivery_charge", 25)) * 0.80))) for o in delivered_all)

    partner_stats: Dict[str, Dict[str, Any]] = {}
    for p in del_partners:
        pname = p.get("name") or "Delivery Partner"
        partner_stats[pname] = {
            "name": pname,
            "email": p.get("email", ""),
            "phone": p.get("phone", "+91 98409 11223"),
            "vehicle": p.get("vehicle", "Community E-Cart"),
            "online": p.get("online", True),
            "deliveries": 0,
            "active_deliveries": 0,
            "fees_collected": 0,
            "earnings": 0,
            "rating": float(p.get("rating", avg_del_rating)),
        }
    for o in all_orders:
        st = o.get("status", "")
        pname = o.get("deliveryPartner") or (del_partners[0]["name"] if del_partners else "")
        if not pname:
            continue
        entry = partner_stats.setdefault(pname, {
            "name": pname,
            "email": o.get("deliveryPartnerEmail", ""),
            "phone": o.get("deliveryPartnerPhone", ""),
            "vehicle": "Community Delivery",
            "online": True,
            "deliveries": 0,
            "active_deliveries": 0,
            "fees_collected": 0,
            "earnings": 0,
            "rating": avg_del_rating,
        })
        chg = int(o.get("delivery_charge", 25))
        comm = int(o.get("delivery_commission", round(chg * 0.80)))
        if st in ("Delivered", "Order Delivered"):
            entry["deliveries"] += 1
            entry["fees_collected"] += chg
            entry["earnings"] += comm
        elif st in ("Delivery Partner Assigned", "Picked Up", "Out for Delivery"):
            entry["active_deliveries"] += 1

    # Order & Revenue Time-Series Analytics (100% live from orders & subscriptions)
    daily_orders_cnt = 0
    weekly_orders_cnt = 0
    monthly_orders_cnt = 0
    daily_order_rev = 0
    weekly_order_rev = 0
    monthly_order_rev = 0
    status_counts_map: Dict[str, int] = {}
    pay_mode_map: Dict[str, int] = {}
    day_order_buckets: Dict[str, Dict[str, int]] = {}

    for o in all_orders:
        st = str(o.get("status") or "Order Placed")
        status_counts_map[st] = status_counts_map.get(st, 0) + 1
        ps = str(o.get("paymentStatus") or "UPI")
        mode_key = "UPI QR" if "upi" in ps.lower() else ("Wallet" if "wallet" in ps.lower() else "COD")
        pay_mode_map[mode_key] = pay_mode_map.get(mode_key, 0) + 1

        odt = _parse_iso_dt(o.get("created_at") or o.get("updated_at")) or now
        okey = odt.strftime("%Y-%m-%d")
        tot = int(o.get("total", 0))
        day_b = day_order_buckets.setdefault(okey, {"count": 0, "revenue": 0, "commission": 0})
        day_b["count"] += 1
        day_b["revenue"] += tot
        day_b["commission"] += int(o.get("platform_commission", round(tot * 0.10)))
        if okey == today_key:
            daily_orders_cnt += 1
            daily_order_rev += tot
        if odt >= week_cutoff:
            weekly_orders_cnt += 1
            weekly_order_rev += tot
        if odt >= month_cutoff:
            monthly_orders_cnt += 1
            monthly_order_rev += tot

    trend_dates = sorted(day_order_buckets.keys())
    trend_counts = [day_order_buckets[d]["count"] for d in trend_dates]
    trend_revenue = [day_order_buckets[d]["revenue"] for d in trend_dates]
    trend_commission = [day_order_buckets[d]["commission"] for d in trend_dates]

    # Subscription Analytics
    sub_status_counts = {"Active": 0, "Expiring Soon": 0, "Expired": 0, "Pending Payment": 0}
    weekly_sub_cnt = 0
    monthly_sub_cnt = 0
    weekly_sub_rev = 0
    monthly_sub_rev = 0
    sub_day_rev: Dict[str, int] = {}
    for s in chef_subs:
        sst = s.get("subscription_status", "Pending Payment")
        sub_status_counts[sst] = sub_status_counts.get(sst, 0) + 1
        if s.get("package_id") == "weekly":
            weekly_sub_cnt += 1
            if s.get("payment_status") == "Paid":
                weekly_sub_rev += int(s.get("amount") or 0)
        elif s.get("package_id") == "monthly":
            monthly_sub_cnt += 1
            if s.get("payment_status") == "Paid":
                monthly_sub_rev += int(s.get("amount") or 0)
        if s.get("payment_status") == "Paid":
            sdt = _parse_iso_dt(s.get("start_date") or s.get("created_at")) or now
            sk = sdt.strftime("%Y-%m-%d")
            sub_day_rev[sk] = sub_day_rev.get(sk, 0) + int(s.get("amount") or 0)

    return {
        "summary": {
            "total_customers": max(len(cust_users), len(all_customers)),
            "total_chefs": len(all_chefs),
            "total_delivery": len(del_partners),
            "total_food_listings": len(all_dishes),
            "total_orders": len(all_orders),
            "active_orders": pending_orders,
            "accepted_orders": accepted_orders,
            "rejected_orders": rejected_orders,
            "completed_orders": completed_orders,
            "cancelled_orders": cancelled_orders,
            "published_dishes": published_dishes_cnt,
            "unpublished_dishes": unpublished_dishes_cnt,
            "normal_dishes_count": normal_dishes_cnt,
            "healthy_dishes_count": healthy_dishes_cnt,
            "total_revenue": order_revenue + sub_revenue,
            "subscription_revenue": sub_revenue,
            "chef_subscription_revenue": chef_sub_revenue,
            "pending_chef_approvals": pending_chef_order_approvals + pending_chefs_count,
        },
        "revenue_streams": {
            "order_revenue": order_revenue,
            "commission_revenue": commission_revenue,
            "subscription_revenue": sub_revenue,
            "chef_subscription_revenue": chef_sub_revenue,
            "customer_subscription_revenue": cust_sub_revenue,
            "bulk_order_revenue": bulk_revenue,
            "special_order_revenue": special_revenue,
            "total_platform_volume": order_revenue + sub_revenue,
        },
        "orders_split": {
            "pending": pending_orders,
            "accepted": accepted_orders,
            "rejected": rejected_orders,
            "completed": completed_orders,
            "cancelled": cancelled_orders,
            "total": len(all_orders),
        },
        "customer_analytics": {
            "total_registered": max(len(cust_users), len(all_customers)),
            "active_count": active_cust_count,
            "inactive_count": inactive_cust_count,
            "growth_labels": growth_labels,
            "growth_counts": growth_counts,
            "order_freq_labels": list(freq_bins.keys()),
            "order_freq_counts": list(freq_bins.values()),
            "details": customer_details,
        },
        "chef_analytics": {
            "total_registered": len(all_chefs),
            "approved_count": approved_chefs_count,
            "pending_count": pending_chefs_count,
            "chef_names": [c["kitchen_name"] for c in best_chefs],
            "chef_orders": [c["orders_count"] for c in best_chefs],
            "chef_gross_sales": [c["total_sales"] for c in best_chefs],
            "chef_net_earnings": [c["net_earnings"] for c in best_chefs],
        },
        "delivery_analytics": {
            "total_partners": len(del_partners),
            "completed_deliveries": len(delivered_all),
            "active_deliveries": len(picked_up_all),
            "pending_deliveries": max(0, pending_orders - len(picked_up_all)),
            "partner_names": [p["name"] for p in partner_stats.values()],
            "partner_deliveries": [p["deliveries"] for p in partner_stats.values()],
            "partner_earnings": [p["earnings"] for p in partner_stats.values()],
            "partner_ratings": [p["rating"] for p in partner_stats.values()],
            "partner_details": list(partner_stats.values()),
        },
        "food_analytics": {
            "category_labels": list(cat_counts.keys()),
            "category_counts": list(cat_counts.values()),
            "veg_count": veg_count,
            "non_veg_count": non_veg_count,
            "available_count": len(available_dishes),
            "unavailable_count": len(unavailable_dishes),
            "top_item_names": [it["name"] for it in most_ordered_items[:8]],
            "top_item_qty": [it["qty"] for it in most_ordered_items[:8]],
            "top_item_revenue": [it["revenue"] for it in most_ordered_items[:8]],
        },
        "order_analytics": {
            "daily_orders": daily_orders_cnt,
            "weekly_orders": weekly_orders_cnt,
            "monthly_orders": monthly_orders_cnt,
            "completed": completed_orders,
            "pending": pending_orders,
            "cancelled": cancelled_orders,
            "status_labels": list(status_counts_map.keys()),
            "status_counts": list(status_counts_map.values()),
            "trend_dates": trend_dates,
            "trend_counts": trend_counts,
        },
        "revenue_analytics": {
            "total_food_sales": order_revenue,
            "platform_commission": commission_revenue,
            "delivery_charges": tot_del_charges,
            "chef_earnings": chef_earnings_total,
            "delivery_partner_earnings": tot_del_comm,
            "subscription_revenue": sub_revenue,
            "chef_subscription_revenue": chef_sub_revenue,
            "customer_subscription_revenue": cust_sub_revenue,
            "avg_order_value": round(order_revenue / len(all_orders)) if all_orders else 0,
            "daily_revenue": daily_order_rev,
            "weekly_revenue": weekly_order_rev,
            "monthly_revenue": monthly_order_rev,
            "trend_dates": trend_dates,
            "trend_food_revenue": trend_revenue,
            "trend_commission": trend_commission,
            "payment_mode_labels": list(pay_mode_map.keys()),
            "payment_mode_counts": list(pay_mode_map.values()),
        },
        "subscription_analytics": {
            "active": sub_status_counts["Active"],
            "expiring_soon": sub_status_counts["Expiring Soon"],
            "expired": sub_status_counts["Expired"],
            "pending_payment": sub_status_counts["Pending Payment"],
            "weekly_count": weekly_sub_cnt,
            "monthly_count": monthly_sub_cnt,
            "weekly_revenue": weekly_sub_rev,
            "monthly_revenue": monthly_sub_rev,
            "total_revenue": chef_sub_revenue,
            "trend_dates": sorted(sub_day_rev.keys()),
            "trend_revenue": [sub_day_rev[d] for d in sorted(sub_day_rev.keys())],
        },
        "ratings_analytics": {
            "star_labels": ["1 ★", "2 ★", "3 ★", "4 ★", "5 ★"],
            "food_star_counts": food_stars,
            "delivery_star_counts": del_stars,
            "avg_food_rating": avg_rating,
            "avg_delivery_rating": avg_del_rating,
        },
        "best_chefs": best_chefs,
        "inactive_chefs": inactive_chefs,
        "most_ordered_items": most_ordered_items,
        "food_performance": perf_bundle["food_performance"],
        "high_selling_foods": perf_bundle["high_selling_foods"],
        "low_selling_foods": perf_bundle["low_selling_foods"],
        "food_availability": {
            "available_count": len(available_dishes),
            "unavailable_count": len(unavailable_dishes),
            "published_count": published_dishes_cnt,
            "unpublished_count": unpublished_dishes_cnt,
            "normal_count": normal_dishes_cnt,
            "healthy_count": healthy_dishes_cnt,
            "preorder_count": len(preorder_dishes),
            "unavailable_items": [{"id": d["id"], "name": d["name"], "chef": d["chef"]} for d in unavailable_dishes],
        },
        "wastage_report": {
            "total_prepared": tot_prepared,
            "total_sold": tot_sold,
            "total_remaining": perf_totals["total_remaining"],
            "total_leftover": tot_leftover,
            "sales_pct": perf_totals["sales_pct"],
            "unsold_pct": perf_totals["unsold_pct"],
            "waste_pct": waste_pct,
        },
        "satisfaction_report": {
            "average_rating": avg_rating,
            "total_reviews": len(all_reviews),
            "five_star_count": sum(1 for r in all_reviews if float(r.get("rating", 0)) >= 4.8),
            "average_delivery_rating": avg_del_rating,
            "delivery_reviews_count": len(delivery_reviews),
        },
        "delivery_performance": {
            "partners": del_partners,
            "completed_deliveries": len(delivered_all),
            "active_deliveries": len(picked_up_all),
            "total_delivery_charges": tot_del_charges,
            "total_delivery_commission": tot_del_comm,
            "average_delivery_rating": avg_del_rating,
            "delivery_reviews": delivery_reviews,
        },
    }


def _sync_dynamic_festival_promotions(dbm: DatabaseManager) -> List[Dict[str, Any]]:
    """Auto-activate promotions within today's date window and deactivate expired offers."""
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    current_month = datetime.now(timezone.utc).month
    promos = list(dbm.collection("promotions").find({}))
    active_list: List[Dict[str, Any]] = []
    for p in promos:
        start_d = p.get("start_date")
        end_d = p.get("end_date")
        is_active = bool(p.get("active", True))
        if start_d and end_d:
            should_be_active = (start_d <= today_str <= end_d)
            if p.get("manual_override") is True:
                should_be_active = is_active and (today_str <= end_d)
            if should_be_active != is_active:
                dbm.collection("promotions").update_one(
                    {"id": p["id"]},
                    {"$set": {"active": should_be_active}},
                )
                p["active"] = should_be_active
        elif p.get("festival_month") and int(p["festival_month"]) == current_month:
            p["active"] = True
        if p.get("active"):
            active_list.append(_clean_doc(p))
    active_list.sort(key=lambda x: int(x.get("id", 0)))
    return active_list


def _parse_search_fallback(query: str) -> Dict[str, Any]:
    """Deterministic fallback parser for natural-language food craving queries."""
    q = (query or "").strip().lower()
    diet: Optional[str] = None
    if "non-veg" in q or "non veg" in q or "chicken" in q or "mutton" in q or "fish" in q:
        diet = "Non-Veg"
    elif "veg" in q or "vegetarian" in q or "paneer" in q:
        diet = "Veg"

    category: Optional[str] = None
    if "healthy breakfast" in q:
        category = "Healthy Breakfast"
    elif "healthy lunch" in q:
        category = "Healthy Lunch"
    elif "healthy drinks" in q or "drinks" in q:
        category = "Healthy Drinks"
    elif "protein snacks" in q:
        category = "Protein Snacks"
    elif "protein-rich" in q or "protein rich" in q:
        category = "Protein-Rich Foods"
    elif "healthy" in q:
        category = "Healthy"
    else:
        for cat in ("breakfast", "lunch", "dinner", "snacks"):
            if cat in q:
                category = cat.capitalize()
                break

    max_price: Optional[int] = None
    price_match = re.search(r"(?:under|below|less than|<=?|₹|rs\.?)\s*(\d+)", q) or re.search(r"(\d+)", q)
    if price_match:
        max_price = int(price_match.group(1))

    stop_words = {
        "veg", "vegetarian", "non", "non-veg", "breakfast", "lunch", "dinner",
        "snacks", "under", "below", "less", "than", "rs", "inr", "for", "with", "and",
    }
    tokens = [
        tok for tok in re.findall(r"[a-z]+", q)
        if tok not in stop_words
    ]
    return {
        "diet": diet,
        "category": category,
        "max_price": max_price,
        "keywords": tokens,
        "source": "deterministic_parser",
    }


def parse_craving_with_groq(query: str) -> Dict[str, Any]:
    """Use Groq llama-3.3-70b-versatile to extract structured search filters, with fallback."""
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key or not query.strip():
        return _parse_search_fallback(query)

    try:
        from groq import Groq

        client = Groq(api_key=api_key)
        completion = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            temperature=0,
            max_tokens=150,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Extract food search filters from user text as JSON with keys: "
                        "diet ('Veg' | 'Non-Veg' | null), "
                        "category ('Breakfast' | 'Lunch' | 'Dinner' | 'Snacks' | null), "
                        "max_price (integer or null), keywords (list of strings). "
                        "Return ONLY valid JSON."
                    ),
                },
                {"role": "user", "content": query},
            ],
        )
        raw = (completion.choices[0].message.content or "").strip()
        parsed = json.loads(raw)
        return {
            "diet": parsed.get("diet"),
            "category": parsed.get("category"),
            "max_price": parsed.get("max_price"),
            "keywords": parsed.get("keywords") or [],
            "source": "groq",
        }
    except Exception:
        return _parse_search_fallback(query)


def _build_customer_peer_lookup(dbm: DatabaseManager) -> Dict[str, Dict[str, str]]:
    """Build sanitized {email: {name, profile_picture}} lookup for authorized peer headers."""
    peers: Dict[str, Dict[str, str]] = {}
    for c in dbm.collection("customers").find({}):
        em = str(c.get("email") or "").strip().lower()
        if em:
            peers[em] = {
                "name": str(c.get("name") or "Customer").strip(),
                "profile_picture": str(c.get("profile_picture") or c.get("avatar") or "").strip(),
            }
    for u in dbm.collection("users").find({"role": "customer"}):
        em = str(u.get("email") or "").strip().lower()
        if em and em not in peers:
            peers[em] = {
                "name": str(u.get("name") or "Customer").strip(),
                "profile_picture": str(u.get("profile_picture") or "").strip(),
            }
    return peers


def _build_avatar_lookup(dbm: DatabaseManager) -> Dict[str, str]:
    """Build {email_lower: avatar_url} lookup for chat participants."""
    avatars: Dict[str, str] = {}
    for c in dbm.collection("customers").find({}):
        em = str(c.get("email") or "").strip().lower()
        if em:
            avatars[em] = _ensure_persistent_user_avatar(dbm, {"email": em, "name": c.get("name", ""), "role": "customer", "profile_picture": c.get("profile_picture") or c.get("avatar", "")})
    for ch in dbm.collection("chefs").find({}):
        em = str(ch.get("email") or "").strip().lower()
        if em:
            avatars[em] = _ensure_persistent_user_avatar(dbm, {"email": em, "name": ch.get("name", ""), "role": "chef", "profile_pic": ch.get("profile_pic", "")})
    for dp in dbm.collection("delivery_partners").find({}):
        em = str(dp.get("email") or "").strip().lower()
        if em:
            avatars[em] = _ensure_persistent_user_avatar(dbm, {"email": em, "name": dp.get("name", ""), "role": "delivery", "profile_picture": dp.get("profile_picture", "")})
    for u in dbm.collection("users").find({}):
        em = str(u.get("email") or "").strip().lower()
        if em and (em not in avatars or is_placeholder_avatar(avatars[em])):
            avatars[em] = _ensure_persistent_user_avatar(dbm, u)
    return avatars


def _resolve_chef_for_chat(
    dbm: DatabaseManager,
    chef_email: str = "",
    chef_name: str = "",
    order_doc: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    """Resolve canonical chef email & kitchen name for strict 1-to-1 Customer<->Chef chat isolation."""
    ce = str(chef_email or "").strip().lower()
    cn = str(chef_name or (order_doc.get("chefName") if order_doc else "") or "").strip()
    chefs = _clean_docs(dbm.collection("chefs").find({}))
    matched = None
    if ce:
        matched = next((c for c in chefs if str(c.get("email") or "").strip().lower() == ce), None)
    if not matched and cn:
        cn_low = cn.lower()
        matched = next(
            (
                c for c in chefs
                if str(c.get("kitchen_name") or "").strip().lower() == cn_low
                or str(c.get("name") or "").strip().lower() == cn_low
            ),
            None,
        )
    if not matched and chefs:
        matched = next(
            (c for c in chefs if str(c.get("email") or "").strip().lower() == "priya.chef@emeraldheights.in"),
            chefs[0],
        )
    if matched:
        resolved_email = str(matched.get("email") or "").strip().lower()
        resolved_name = str(matched.get("kitchen_name") or matched.get("name") or "Home Chef").strip()
        resolved_avatar = _ensure_persistent_user_avatar(dbm, {**matched, "role": "chef"})
        return {"email": resolved_email, "name": resolved_name, "avatar": resolved_avatar}
    return {"email": ce or "priya.chef@emeraldheights.in", "name": cn or "Home Chef", "avatar": resolve_default_human_avatar(cn or "Priya", ce, "chef")}


def _resolve_user_record(dbm: DatabaseManager, email: str = "", role: str = "customer") -> Dict[str, str]:
    """Return canonical {user_id, email, name, kitchen_name, avatar, role} for an authenticated participant."""
    em = str(email or "").strip().lower()
    u = dbm.collection("users").find_one({"email": em}) if em else None
    r_val = str((u or {}).get("role") or role or "customer").strip().lower()
    uid = _ensure_user_id(dbm, u) if u else resolve_default_user_id(em or "unknown", r_val)
    role_doc = None
    if em:
        if r_val == "chef":
            role_doc = dbm.collection("chefs").find_one({"email": em})
        elif r_val == "delivery":
            role_doc = dbm.collection("delivery_partners").find_one({"email": em})
        else:
            role_doc = dbm.collection("customers").find_one({"email": em})
    name = str((role_doc or {}).get("name") or (u or {}).get("name") or "Resident").strip()
    kitchen_name = str((role_doc or {}).get("kitchen_name") or (u or {}).get("kitchen_name") or "").strip()
    avatar = _ensure_persistent_user_avatar(dbm, u or {"email": em, "name": name, "role": r_val})
    return {
        "user_id": uid,
        "email": em,
        "name": name,
        "kitchen_name": kitchen_name,
        "avatar": avatar,
        "role": r_val,
    }


def _format_msg_date_time(dt_val: Optional[datetime] = None) -> tuple[str, str, str]:
    """Return (iso_str, message_date, message_time) e.g. ('09 December 2026', '10:30 AM')."""
    dt = dt_val or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local_dt = dt.astimezone()
    return (
        dt.isoformat(),
        local_dt.strftime("%d %B %Y"),
        local_dt.strftime("%I:%M %p").lstrip("0"),
    )


def _upsert_order_conversation(
    dbm: DatabaseManager,
    channel: str,
    order_doc: Optional[Dict[str, Any]],
    last_message: str = "",
    last_message_at: str = "",
    extra_cust_email: str = "",
    extra_chef_email: str = "",
    extra_chef_name: str = "",
) -> Dict[str, Any]:
    """Create or update an order-linked private conversation record in `conversations`."""
    oid = str((order_doc or {}).get("id") or "GENERAL").strip()
    cust_email = str((order_doc or {}).get("customerEmail") or extra_cust_email or "").strip().lower()
    cust_info = _resolve_user_record(dbm, cust_email, "customer") if cust_email else {
        "user_id": "", "email": "", "name": (order_doc or {}).get("customerName", "Customer"), "avatar": resolve_default_human_avatar("Customer", "", "customer"),
    }
    chef_info_raw = _resolve_chef_for_chat(
        dbm,
        str((order_doc or {}).get("chef_email") or extra_chef_email or "").strip().lower(),
        str((order_doc or {}).get("chefName") or extra_chef_name or "").strip(),
        order_doc,
    )
    chef_rec = _resolve_user_record(dbm, chef_info_raw["email"], "chef")
    del_email = str((order_doc or {}).get("deliveryPartnerEmail") or "").strip().lower()
    del_rec = _resolve_user_record(dbm, del_email, "delivery") if del_email else {
        "user_id": "", "email": "", "name": str((order_doc or {}).get("deliveryPartner") or "").strip(), "avatar": "",
    }
    food_summary = str((order_doc or {}).get("itemsSummary") or "Order Conversation").strip()

    if channel == "customer_chef":
        conv_id = f"customer_chef::{oid}::{cust_info['user_id'] or cust_email}::{chef_rec['user_id'] or chef_rec['email']}" if oid != "GENERAL" else f"customer_chef::{cust_email}::{chef_rec['email']}"
        p_ids = [x for x in (cust_info["user_id"], chef_rec["user_id"]) if x]
        p_emails = [x for x in (cust_email, chef_rec["email"]) if x]
    elif channel == "customer_delivery":
        conv_id = f"customer_delivery::{oid}::{cust_info['user_id'] or cust_email}::{del_rec['user_id'] or del_email}"
        p_ids = [x for x in (cust_info["user_id"], del_rec["user_id"]) if x]
        p_emails = [x for x in (cust_email, del_email) if x]
    elif channel == "delivery_chef":
        conv_id = f"delivery_chef::{oid}::{del_rec['user_id'] or del_email}::{chef_rec['user_id'] or chef_rec['email']}"
        p_ids = [x for x in (del_rec["user_id"], chef_rec["user_id"]) if x]
        p_emails = [x for x in (del_email, chef_rec["email"]) if x]
    else:
        conv_id = f"customer_support::{cust_email or 'general'}::SUPPORT"
        p_ids = [x for x in (cust_info["user_id"],) if x]
        p_emails = [x for x in (cust_email,) if x]

    now_iso = _utc_now_iso()
    existing = dbm.collection("conversations").find_one({"conversation_id": conv_id})
    doc = {
        "conversation_id": conv_id,
        "channel": channel,
        "order_id": oid,
        "food_summary": food_summary,
        "customer_id": cust_info["user_id"],
        "customer_email": cust_email,
        "customer_name": cust_info["name"],
        "customer_avatar": cust_info["avatar"],
        "chef_id": chef_rec["user_id"],
        "chef_email": chef_rec["email"],
        "chef_name": chef_rec["name"],
        "chef_kitchen_name": chef_rec["kitchen_name"] or chef_info_raw["name"],
        "chef_avatar": chef_rec["avatar"],
        "delivery_partner_id": del_rec["user_id"],
        "delivery_partner_email": del_email,
        "delivery_partner_name": del_rec["name"],
        "delivery_partner_avatar": del_rec["avatar"],
        "participant_ids": p_ids,
        "participant_emails": p_emails,
        "last_message": last_message or (existing or {}).get("last_message", ""),
        "last_message_at": last_message_at or (existing or {}).get("last_message_at", now_iso),
        "updated_at": now_iso,
    }
    if existing:
        dbm.collection("conversations").update_one({"conversation_id": conv_id}, {"$set": doc})
    else:
        doc["created_at"] = now_iso
        dbm.collection("conversations").insert_one(doc)
    return _clean_doc(doc)


def _sync_missing_order_conversations(dbm: DatabaseManager) -> None:
    """Ensure every order has its authorized Customer<->Chef (and assigned Delivery) conversations."""
    for ord_doc in dbm.collection("orders").find({}):
        oid = str(ord_doc.get("id") or "").strip()
        if not oid:
            continue
        _upsert_order_conversation(dbm, "customer_chef", ord_doc)
        if ord_doc.get("deliveryPartnerEmail"):
            _upsert_order_conversation(dbm, "customer_delivery", ord_doc)
            _upsert_order_conversation(dbm, "delivery_chef", ord_doc)


def _filter_conversations_for_user(dbm: DatabaseManager, user: Optional[Dict[str, Any]], admin_monitor: bool = False) -> List[Dict[str, Any]]:
    """Return ONLY conversations that the authenticated user is explicitly authorized to access."""
    if not user:
        return []
    role = str(user.get("role") or "").strip().lower()
    user_email = str(user.get("email") or "").strip().lower()
    user_id = _ensure_user_id(dbm, user)
    convs = _clean_docs(dbm.collection("conversations").find({}))
    out: List[Dict[str, Any]] = []
    for c in convs:
        ch = str(c.get("channel") or "").strip().lower()
        if role == "admin":
            if not admin_monitor and ch != "customer_support":
                continue
            out.append(c)
            continue
        p_ids = [str(x).strip() for x in (c.get("participant_ids") or []) if x]
        p_emails = [str(x).strip().lower() for x in (c.get("participant_emails") or []) if x]
        if role == "customer":
            if ch not in ("customer_chef", "customer_delivery", "customer_support"):
                continue
            if (user_id and c.get("customer_id") == user_id) or c.get("customer_email") == user_email or user_email in p_emails or user_id in p_ids:
                out.append(c)
        elif role == "chef":
            if ch not in ("customer_chef", "delivery_chef"):
                continue
            if ch == "delivery_chef" and not c.get("delivery_partner_email"):
                continue
            if (user_id and c.get("chef_id") == user_id) or c.get("chef_email") == user_email or user_email in p_emails or user_id in p_ids:
                out.append(c)
        elif role == "delivery":
            if ch not in ("customer_delivery", "delivery_chef"):
                continue
            if (user_id and c.get("delivery_partner_id") == user_id) or c.get("delivery_partner_email") == user_email:
                out.append(c)
    out.sort(key=lambda x: str(x.get("last_message_at") or x.get("updated_at") or ""), reverse=True)
    return out


def _filter_chat_messages_for_user(
    dbm: DatabaseManager,
    user: Optional[Dict[str, Any]],
    filt_extra: Optional[Dict[str, Any]] = None,
    admin_monitor: bool = False,
) -> List[Dict[str, Any]]:
    """Enforce strict role, user_id, per-order, and 1-to-1 participant isolation on chat messages."""
    if not user:
        return []
    role = user.get("role", "")
    user_email = (user.get("email") or "").strip().lower()
    user_id = _ensure_user_id(dbm, user)
    chef_kitchen_low = str(user.get("kitchen_name") or "").strip().lower()
    filt_query = dict(filt_extra or {})
    chef_email_filter = str(filt_query.pop("chef_email", "") or "").strip().lower()

    raw_msgs = _clean_docs(dbm.collection("chat_messages").find(filt_query))
    allowed_channels = {
        "customer": {"customer_chef", "customer_delivery", "customer_support"},
        "chef": {"customer_chef", "delivery_chef"},
        "delivery": {"customer_delivery", "delivery_chef"},
        "admin": {"customer_chef", "customer_delivery", "delivery_chef", "customer_support"} if admin_monitor else {"customer_support"},
    }.get(role, set())
    peer_lookup = _build_customer_peer_lookup(dbm) if role in ("chef", "delivery", "admin") else {}
    avatar_lookup = _build_avatar_lookup(dbm)
    orders_by_id = {str(o.get("id") or ""): o for o in _clean_docs(dbm.collection("orders").find({}))}

    result: List[Dict[str, Any]] = []
    for m in raw_msgs:
        ch = (m.get("channel") or "").strip().lower()
        if ch not in allowed_channels:
            continue
        cleared_by = [str(e).strip().lower() for e in (m.get("cleared_by") or [])]
        if user_email and user_email in cleared_by:
            continue
        msg_cust = (m.get("customer_email") or "").strip().lower()
        msg_cust_id = str(m.get("customer_id") or "").strip()
        msg_chef_email = (m.get("chef_email") or "").strip().lower()
        msg_chef_id = str(m.get("chef_id") or "").strip()
        msg_chef_name = (m.get("chef_name") or "").strip().lower()
        msg_del_email = (m.get("delivery_partner_email") or "").strip().lower()
        msg_del_id = str(m.get("delivery_partner_id") or "").strip()
        s_email = (m.get("sender_email") or "").strip().lower()
        r_email = (m.get("recipient_email") or "").strip().lower()
        s_id = str(m.get("sender_id") or "").strip()
        r_id = str(m.get("receiver_id") or "").strip()
        ord_doc = orders_by_id.get(str(m.get("order_id") or "").strip())

        if role == "customer":
            if msg_cust_id and user_id and msg_cust_id != user_id:
                continue
            if msg_cust:
                if msg_cust != user_email:
                    continue
            elif user_email not in (s_email, r_email) and user_id not in (s_id, r_id):
                continue
            if chef_email_filter and ch == "customer_chef":
                if msg_chef_email and msg_chef_email != chef_email_filter:
                    continue
        elif role == "chef":
            if ch == "delivery_chef":
                # Only show delivery_chef messages for orders assigned to this chef AND an assigned delivery partner
                if not ord_doc or not str(ord_doc.get("deliveryPartnerEmail") or "").strip():
                    if msg_del_email == "" and msg_chef_email != user_email:
                        continue
                ord_chef_em = str((ord_doc or {}).get("chef_email") or "").strip().lower()
                ord_chef_nm = str((ord_doc or {}).get("chefName") or "").strip().lower()
                if msg_chef_email and msg_chef_email != user_email:
                    continue
                if ord_chef_em and ord_chef_em != user_email:
                    continue
                if not msg_chef_email and not ord_chef_em and chef_kitchen_low and ord_chef_nm and ord_chef_nm != chef_kitchen_low:
                    continue
            else:
                if msg_chef_id and user_id and msg_chef_id != user_id:
                    continue
                if msg_chef_email:
                    if msg_chef_email != user_email:
                        continue
                elif msg_chef_name and chef_kitchen_low and msg_chef_name != chef_kitchen_low:
                    continue
        elif role == "delivery":
            ord_del_em = str((ord_doc or {}).get("deliveryPartnerEmail") or "").strip().lower()
            if msg_del_id and user_id and msg_del_id != user_id:
                continue
            if msg_del_email:
                if msg_del_email != user_email:
                    continue
            elif ord_del_em:
                if ord_del_em != user_email:
                    continue
            elif s_email != user_email and r_email != user_email:
                continue

        if role in ("chef", "delivery", "admin") and ch != "delivery_chef":
            cust_key = msg_cust or (s_email if m.get("sender_role") == "customer" else r_email)
            peer = peer_lookup.get(cust_key, {})
            if peer:
                m = {**m, "customer_name": peer["name"], "customer_avatar": peer["profile_picture"]}

        s_avatar = str(m.get("sender_avatar") or "").strip()
        if is_placeholder_avatar(s_avatar):
            s_role = str(m.get("sender_role") or "customer").strip().lower()
            s_avatar = avatar_lookup.get(s_email) or (
                avatar_lookup.get(msg_cust) if s_role == "customer" and msg_cust else ""
            ) or (
                avatar_lookup.get(msg_chef_email) if s_role == "chef" and msg_chef_email else ""
            ) or resolve_default_human_avatar(str(m.get("sender_name") or ""), s_email, s_role)

        # Ensure formatted message_date & message_time always present
        if not m.get("message_date") or not m.get("message_time"):
            try:
                parsed_dt = datetime.fromisoformat(str(m.get("created_at") or "").replace("Z", "+00:00"))
            except ValueError:
                parsed_dt = datetime.now(timezone.utc)
            _, d_str, t_str = _format_msg_date_time(parsed_dt)
            m = {**m, "message_date": d_str, "message_time": t_str}

        m = {**m, "sender_avatar": s_avatar}
        result.append(m)
    result.sort(key=lambda x: str(x.get("created_at") or ""))
    return result


def _sanitize_customer_profile(cust: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Expose only non-sensitive profile summary fields unless needed for delivery checkout."""
    if not cust:
        return None
    doc = _clean_doc(cust)
    pic = doc.get("profile_picture") or doc.get("avatar") or ""
    return {
        "id": doc.get("id"),
        "name": doc.get("name", "Resident"),
        "avatar": pic,
        "profile_picture": pic,
        "wallet_balance": doc.get("wallet_balance", 2000),
        "active_subscription": doc.get("active_subscription"),
        "diet_preference": doc.get("diet_preference", ""),
        "spice_preference": doc.get("spice_preference", ""),
        "delivery_notes": doc.get("delivery_notes", ""),
        "verified_resident": bool(doc.get("verified_resident", True)),
        "total_orders": int(doc.get("total_orders", 0)),
        "total_spent": int(doc.get("total_spent", 0)),
    }


def create_app(db_manager: Optional[DatabaseManager] = None) -> Flask:
    app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="/static")
    app.secret_key = os.getenv("FLASK_SECRET_KEY", "gck-emerald-heights-dev-secret-2026")
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

    dbm = db_manager or get_db_manager()
    _ensure_admin_and_usernames(dbm)
    _ensure_subscription_plans(dbm)
    db_status = dbm.get_status()
    logger.info(
        "Backend initialized | db_connected=%s | db_mode=%s | db_name=%s | db_url=%s",
        db_status["connected"],
        db_status["mode"],
        db_status["db_name"],
        db_status["url"],
    )

    def require_auth(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if not session.get("user"):
                return jsonify({"error": "Authentication required"}), 401
            return fn(*args, **kwargs)
        return wrapper

    def require_roles(*allowed_roles: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            @wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                user = session.get("user")
                if not user:
                    return jsonify({"error": "Authentication required"}), 401
                if user.get("role") not in allowed_roles:
                    return jsonify({"error": "Forbidden for current role"}), 403
                return fn(*args, **kwargs)
            return wrapper
        return decorator

    @app.get("/")
    def serve_index() -> Response:
        index_path = os.path.join(BASE_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()
        bridge_tag = '<script src="/backend_sync.js"></script>'
        if bridge_tag not in html:
            html = html.replace("</body>", f"  {bridge_tag}\n</body>")
        return Response(html, mimetype="text/html")

    @app.get("/backend_sync.js")
    def serve_backend_sync() -> Response:
        return send_from_directory(STATIC_DIR, "backend_sync.js", mimetype="application/javascript")

    @app.get("/api/health")
    def health_check() -> Any:
        col_names = dbm.db.list_collection_names()
        db_status = dbm.get_status()
        return jsonify({
            "status": "ok",
            "service": "Gated Community Kitchen",
            "database_connected": db_status["connected"],
            "database_mode": db_status["mode"],
            "database_name": db_status["db_name"],
            "database_url": db_status["url"],
            "database_fallback_target": db_status["fallback_target"],
            "database_error": db_status["error"],
            "collections_expected": len(COLLECTIONS),
            "collections": COLLECTIONS,
            "active_collections": col_names,
            "timestamp": _utc_now_iso(),
        })

    @app.post("/api/auth/login")
    def auth_login() -> Any:
        payload = request.get_json(silent=True) or {}
        role = (payload.get("role") or "").strip().lower()
        identifier = (
            payload.get("username")
            or payload.get("email")
            or payload.get("name")
            or ""
        ).strip()
        flat_no = (payload.get("flat_no") or "").strip()
        password = payload.get("password") or ""

        if not role or not identifier or not password:
            return jsonify({"error": "Role, name/username or email, and password are required."}), 400

        id_lower = identifier.lower()
        user = dbm.collection("users").find_one({"email": id_lower})
        if not user:
            for candidate in dbm.collection("users").find({"role": role}):
                cand_email = str(candidate.get("email") or "").strip().lower()
                cand_user = str(candidate.get("username") or "").strip().lower()
                cand_name = str(candidate.get("name") or "").strip().lower()
                cand_prefix = cand_email.split("@")[0].split(".")[0].lower() if cand_email else ""
                if id_lower in {cand_user, cand_name, cand_prefix} - {""}:
                    user = candidate
                    break
        if not user and role == "admin" and id_lower in ("admin", "administrator", "emerald heights admin"):
            user = dbm.collection("users").find_one({"role": "admin"})
        if not user or user.get("role") != role:
            return jsonify({"error": "Invalid role or username/email."}), 401

        if user.get("active") is False:
            return jsonify({"error": "Account is currently disabled by Administrator."}), 403

        password_hash = user.get("password_hash") or ""
        if not password_hash or not check_password_hash(password_hash, password):
            return jsonify({"error": "Invalid password."}), 401

        registered_flat = (user.get("flat_no") or "").strip().lower()
        if flat_no and registered_flat and flat_no.lower() != registered_flat:
            return jsonify({"error": f"Flat verification failed. Expected {user.get('flat_no')}."}), 401

        chef_profile = None
        if role == "chef":
            chef_profile = dbm.collection("chefs").find_one({"email": user["email"]})
        avatar_url = _ensure_persistent_user_avatar(dbm, user)
        uid_val = _ensure_user_id(dbm, user)

        session_user = {
            "user_id": uid_val,
            "email": user["email"],
            "username": user.get("username") or user["email"].split("@")[0].lower(),
            "name": user["name"],
            "role": user["role"],
            "flat_no": user["flat_no"],
            "block": user.get("block", ""),
            "kitchen_name": user.get("kitchen_name", ""),
            "gender": user.get("gender", ""),
            "profile_pic": avatar_url,
            "profile_picture": avatar_url,
        }
        session["user"] = session_user

        wallet_balance = 2000
        active_subscription = None
        if role in ("customer", "admin"):
            cust = dbm.collection("customers").find_one({"email": user["email"]})
            if cust:
                wallet_balance = cust.get("wallet_balance", 2000)
                active_subscription = cust.get("active_subscription")

        return jsonify({
            "ok": True,
            "user": session_user,
            "walletBalance": wallet_balance,
            "activeSubscription": active_subscription,
        })

    @app.post("/api/auth/register")
    def auth_register() -> Any:
        payload = request.get_json(silent=True) or {}
        role = (payload.get("role") or "").strip().lower()
        name = (payload.get("name") or "").strip()
        email = (payload.get("email") or "").strip().lower()
        block = (payload.get("block") or "Block A").strip()
        flat_no = (payload.get("flat_no") or "").strip()
        kitchen_name = (payload.get("kitchen_name") or "").strip()
        password = payload.get("password") or ""
        confirm_password = payload.get("confirm_password")

        if role not in ("customer", "chef", "delivery", "admin"):
            return jsonify({"error": "Invalid role. Choose Customer, Home Chef, Delivery Partner, or Administrator."}), 400
        if len(name) < 2:
            return jsonify({"error": "Full name must be at least 2 characters."}), 400
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            return jsonify({"error": "Please enter a valid email address."}), 400
        if not flat_no:
            return jsonify({"error": "Flat / Unit number is required."}), 400
        if len(password) < 6:
            return jsonify({"error": "Password must be at least 6 characters."}), 400
        if confirm_password is not None and password != confirm_password:
            return jsonify({"error": "Passwords do not match."}), 400

        if dbm.collection("users").find_one({"email": email}):
            return jsonify({"error": "An account with this email already exists. Please sign in."}), 409

        now = _utc_now_iso()
        resolved_kitchen = kitchen_name or (f"{name}'s Home Kitchen" if role == "chef" else "")
        username_val = (payload.get("username") or email.split("@")[0]).strip().lower()
        gender_val = (payload.get("gender") or "").strip().lower()
        avatar_url = resolve_default_human_avatar(name, email, role, gender_val)
        uid_val = resolve_default_user_id(email, role)
        user_doc = {
            "user_id": uid_val,
            "email": email,
            "username": username_val,
            "name": name,
            "role": role,
            "gender": gender_val,
            "flat_no": flat_no,
            "block": block,
            "kitchen_name": resolved_kitchen,
            "profile_pic": avatar_url,
            "profile_picture": avatar_url,
            "password_hash": generate_password_hash(password),
            "active": True,
            "created_at": now,
        }
        dbm.collection("users").insert_one(user_doc)

        wallet_balance = 2000
        if role in ("customer", "admin"):
            dbm.collection("customers").insert_one({
                "email": email,
                "name": name,
                "gender": gender_val,
                "profile_picture": avatar_url,
                "flat_no": flat_no,
                "block": block,
                "wallet_balance": wallet_balance,
                "active_subscription": None,
                "verified_resident": True,
                "created_at": now,
            })
        elif role == "chef":
            dbm.collection("chefs").insert_one({
                "email": email,
                "username": username_val,
                "name": name,
                "gender": gender_val,
                "kitchen_name": resolved_kitchen,
                "flat_no": f"Flat {flat_no}",
                "block": block,
                "rating": 5.0,
                "verified": True,
                "availability_status": "available",
                "specialty": "Homemade Resident Meals",
                "profile_pic": avatar_url,
                "profile_picture": avatar_url,
                "bio": "Resident home chef serving fresh meals.",
                "created_at": now,
            })
        elif role == "delivery":
            dbm.collection("delivery_partners").insert_one({
                "email": email,
                "name": name,
                "gender": gender_val,
                "profile_picture": avatar_url,
                "flat_no": flat_no,
                "block": block,
                "online": True,
                "current_order_id": "#GK1025",
                "delivery_stage": 3,
                "kpi": {"new_orders": 6, "picked_up": 3, "in_delivery": 4, "completed": 12},
                "updated_at": now,
            })

        dbm.collection("notifications").insert_one({
            "role": role,
            "recipient_email": email,
            "title": "Welcome to Emerald Heights Kitchen",
            "message": f"Account verified for {block}, {flat_no}.",
            "read": False,
            "created_at": now,
        })

        session_user = {
            "user_id": uid_val,
            "email": email,
            "username": username_val,
            "name": name,
            "role": role,
            "gender": gender_val,
            "flat_no": flat_no,
            "block": block,
            "kitchen_name": resolved_kitchen,
            "profile_pic": avatar_url,
            "profile_picture": avatar_url,
        }
        session["user"] = session_user

        return jsonify({
            "ok": True,
            "user": session_user,
            "walletBalance": wallet_balance if role in ("customer", "admin") else 0,
            "activeSubscription": None,
        }), 201

    @app.post("/api/auth/logout")
    def auth_logout() -> Any:
        session.pop("user", None)
        return jsonify({"ok": True})

    @app.get("/api/auth/me")
    @require_auth
    def auth_me() -> Any:
        return jsonify({"user": session["user"]})

    @app.get("/api/bootstrap")
    def api_bootstrap() -> Any:
        user = session.get("user")
        all_dishes = [_normalize_dish_availability(d) for d in _clean_docs(dbm.collection("food_items").find({}).sort("id", 1))]
        for d in all_dishes:
            mapped = resolve_food_category_mapping(
                d.get("name", ""),
                d.get("food_type", ""),
                d.get("category", ""),
                bool(d.get("is_healthy", False)),
                d.get("healthy_subcategory", ""),
            )
            d.setdefault("food_type", mapped["food_type"])
            if str(d.get("name") or "").strip().lower() in (
                "idly", "dosai", "poori", "chapathi", "pongal",
                "veg meals", "non-veg meals", "lemon rice", "tomato rice", "curd rice",
                "chicken biryani", "mutton biryani", "parotta", "samosa", "veg puffs", "egg puffs",
                "ragi idly", "oats idly", "millet dosa", "wheat dosa", "chickpea salad",
                "sprouts salad", "ragi cookies", "sprouts chaat",
                "abc juice (apple, beetroot, carrot)", "abc juice", "lemon juice", "buttermilk",
            ):
                d["food_type"] = mapped["food_type"]
                d["category"] = mapped["category"]
                d["is_healthy"] = mapped["is_healthy"]
                d["is_drink"] = mapped["is_drink"]
                d["healthy_subcategory"] = mapped["healthy_subcategory"]
            else:
                d["is_drink"] = bool(d.get("is_drink", mapped["is_drink"]))
        if not user or user["role"] == "customer":
            dishes = [d for d in all_dishes if d.get("published", True) is not False]
        elif user["role"] == "chef":
            kname = user.get("kitchen_name") or ""
            dishes = [
                d for d in all_dishes
                if not kname or not d.get("chef") or d.get("chef") == kname or d.get("chef_email") == user["email"]
            ]
        else:
            dishes = all_dishes
        promotions = _sync_dynamic_festival_promotions(dbm)
        analytics = _clean_doc(dbm.collection("marketing_analytics").find_one({"metric_key": "dashboard_summary"}))
        all_reviews = _clean_docs(dbm.collection("reviews").find({}))
        if not user:
            reviews = []
        elif user["role"] == "delivery":
            reviews = [r for r in all_reviews if r.get("delivery_rating") is not None or r.get("delivery_comment")]
        elif user["role"] == "chef":
            reviews = [
                r for r in all_reviews
                if r.get("food_rating") is not None or (r.get("comment") and str(r.get("comment")).strip())
            ]
        else:
            reviews = all_reviews
        chefs_list = _clean_docs(dbm.collection("chefs").find({}))
        delivery_partner = None
        if user and user.get("role") == "delivery":
            delivery_partner = _clean_doc(dbm.collection("delivery_partners").find_one({"email": user["email"]}))
        if not delivery_partner:
            delivery_partner = _clean_doc(dbm.collection("delivery_partners").find_one({}))

        orders: List[Dict[str, Any]] = []
        wallet_balance = 2000
        active_subscription = None
        cart_items: List[Dict[str, Any]] = []
        notifications: List[Dict[str, Any]] = []
        waste_records: List[Dict[str, Any]] = []
        customer_profile: Optional[Dict[str, Any]] = None
        chef_profile: Optional[Dict[str, Any]] = None
        admin_overview: Optional[Dict[str, Any]] = None
        chef_insights: Optional[Dict[str, Any]] = None
        delivery_insights: Optional[Dict[str, Any]] = None
        admin_insights: Optional[Dict[str, Any]] = None
        calendar_report: Optional[Dict[str, Any]] = None
        chat_messages: List[Dict[str, Any]] = []
        conversations: List[Dict[str, Any]] = []
        chef_sub_plans: List[Dict[str, Any]] = _clean_docs(
            dbm.collection("subscription_plans").find({}).sort("duration_days", 1)
        )
        chef_subscriptions: List[Dict[str, Any]] = []
        chef_current_subscription: Optional[Dict[str, Any]] = None
        chat_customer_peers: Dict[str, Dict[str, str]] = {}

        if user:
            role = user["role"]
            _sync_missing_order_conversations(dbm)
            persisted_avatar = _ensure_persistent_user_avatar(dbm, user)
            user["user_id"] = _ensure_user_id(dbm, user)
            user["profile_pic"] = persisted_avatar
            user["profile_picture"] = persisted_avatar
            session["user"] = user
            chat_messages = _filter_chat_messages_for_user(dbm, user)
            conversations = _filter_conversations_for_user(dbm, user)
            if role in ("chef", "delivery", "admin"):
                all_peers = _build_customer_peer_lookup(dbm)
                rel_emails = {
                    str(o.get("customerEmail") or "").strip().lower()
                    for o in _clean_docs(dbm.collection("orders").find({}))
                    if o.get("customerEmail")
                }
                for m in chat_messages:
                    ce = str(m.get("customer_email") or "").strip().lower()
                    if ce:
                        rel_emails.add(ce)
                for em in rel_emails:
                    if em in all_peers:
                        chat_customer_peers[em] = all_peers[em]
            if role == "customer":
                orders = _clean_docs(
                    dbm.collection("orders").find({"customerEmail": user["email"]})
                )
                cust = dbm.collection("customers").find_one({"email": user["email"]})
                if cust:
                    wallet_balance = cust.get("wallet_balance", 2000)
                    active_subscription = cust.get("active_subscription")
                    customer_profile = _sanitize_customer_profile(cust)
                else:
                    customer_profile = _sanitize_customer_profile({
                        "name": user.get("name", "Resident"),
                        "profile_picture": persisted_avatar,
                        "wallet_balance": wallet_balance,
                    })
                cart_doc = dbm.collection("cart").find_one({"user_email": user["email"]})
                if cart_doc:
                    cart_items = cart_doc.get("items", [])
            elif role == "chef":
                kitchen_name = user.get("kitchen_name") or ""
                chef_profile = _clean_doc(dbm.collection("chefs").find_one({"email": user["email"]}))
                orders = _filter_orders_for_chef(dbm, user)
                waste_records = _clean_docs(dbm.collection("food_waste_records").find({}))
                chef_insights = _compute_chef_insights(dbm, kitchen_name)
                calendar_report = _compute_calendar_report(dbm, None, None, kitchen_name)
                raw_subs = list(dbm.collection("chef_subscriptions").find({"chef_email": user["email"]}))
                chef_subscriptions = sorted(
                    [_enrich_chef_subscription(s, dbm) for s in raw_subs],
                    key=lambda x: x.get("created_at", ""),
                    reverse=True,
                )
                chef_current_subscription = next(
                    (s for s in chef_subscriptions if s.get("subscription_status") in ("Active", "Expiring Soon")),
                    chef_subscriptions[0] if chef_subscriptions else None,
                )
            elif role == "delivery":
                orders = _clean_docs(dbm.collection("orders").find({}))
                delivery_insights = _compute_delivery_insights(dbm, user["email"])
                calendar_report = _compute_delivery_calendar_report(dbm, None, None, user["email"])
            elif role == "admin":
                orders = _clean_docs(dbm.collection("orders").find({}))
                cust = dbm.collection("customers").find_one({"email": user["email"]})
                if cust:
                    wallet_balance = cust.get("wallet_balance", 2000)
                    active_subscription = cust.get("active_subscription")
                    customer_profile = _sanitize_customer_profile(cust)
                cart_doc = dbm.collection("cart").find_one({"user_email": user["email"]})
                if cart_doc:
                    cart_items = cart_doc.get("items", [])
                waste_records = _clean_docs(dbm.collection("food_waste_records").find({}))
                chef_insights = _compute_chef_insights(dbm, "")
                delivery_insights = _compute_delivery_insights(dbm, "")
                admin_insights = _compute_admin_insights(dbm)
                calendar_report = _compute_calendar_report(dbm, None, None, "")
                chef_subscriptions = sorted(
                    [_enrich_chef_subscription(s, dbm) for s in dbm.collection("chef_subscriptions").find({})],
                    key=lambda x: x.get("created_at", ""),
                    reverse=True,
                )
                admin_overview = {
                    "users": _clean_docs(dbm.collection("users").find({}, {"password_hash": 0})),
                    "customers": _clean_docs(dbm.collection("customers").find({})),
                    "chefs": chefs_list,
                    "deliveryPartners": _clean_docs(dbm.collection("delivery_partners").find({})),
                    "allPromotions": _clean_docs(dbm.collection("promotions").find({}).sort("id", 1)),
                    "campaigns": _clean_docs(dbm.collection("marketing_campaigns").find({})),
                    "payments": _clean_docs(dbm.collection("payments").find({})),
                    "chefSubscriptions": chef_subscriptions,
                    "chefSubscriptionPlans": chef_sub_plans,
                    "conversations": _filter_conversations_for_user(dbm, user, admin_monitor=True),
                    "monitorMessages": _filter_chat_messages_for_user(dbm, user, {}, admin_monitor=True),
                }

            notifications = _clean_docs(
                dbm.collection("notifications").find(
                    {"$or": [{"recipient_email": user["email"]}, {"role": role}]}
                )
            )
        else:
            orders = []

        return jsonify({
            "sessionUser": user,
            "currentMonth": datetime.now(timezone.utc).strftime("%B"),
            "currentMonthNum": datetime.now(timezone.utc).month,
            "dishes": dishes,
            "chefs": chefs_list,
            "promotions": promotions,
            "orders": orders,
            "cart": cart_items,
            "walletBalance": wallet_balance,
            "activeSubscription": active_subscription,
            "customerProfile": customer_profile,
            "chefProfile": chef_profile,
            "reviews": reviews,
            "chatMessages": chat_messages,
            "conversations": conversations,
            "chatCustomerPeers": chat_customer_peers,
            "notifications": notifications,
            "wasteRecords": waste_records,
            "chefInsights": chef_insights,
            "deliveryInsights": delivery_insights,
            "adminOverview": admin_overview,
            "adminInsights": admin_insights,
            "calendarReport": calendar_report,
            "chefSubscriptionPlans": chef_sub_plans,
            "chefSubscriptions": chef_subscriptions,
            "chefCurrentSubscription": chef_current_subscription,
            "deliveryState": {
                "online": delivery_partner.get("online", True) if delivery_partner else True,
                "stage": delivery_partner.get("delivery_stage", 3) if delivery_partner else 3,
                "kpi": delivery_partner.get("kpi", {}) if delivery_partner else {},
                "currentOrderId": delivery_partner.get("current_order_id", "#GK1025") if delivery_partner else "#GK1025",
                "partnerName": delivery_partner.get("name", "Arun Kumar") if delivery_partner else "Arun Kumar",
                "partnerPhone": delivery_partner.get("phone", "+91 98409 11223") if delivery_partner else "+91 98409 11223",
                "partnerEmail": delivery_partner.get("email", "arun.delivery@emeraldheights.in") if delivery_partner else "arun.delivery@emeraldheights.in",
                "partnerAvatar": (
                    delivery_partner.get("profile_picture")
                    or resolve_default_human_avatar(
                        delivery_partner.get("name", "Arun Kumar") if delivery_partner else "Arun Kumar",
                        delivery_partner.get("email", "arun.delivery@emeraldheights.in") if delivery_partner else "arun.delivery@emeraldheights.in",
                        "delivery",
                    )
                ) if delivery_partner else resolve_default_human_avatar("Arun Kumar", "arun.delivery@emeraldheights.in", "delivery"),
                "vehicle": delivery_partner.get("vehicle", "Community E-Cart #2") if delivery_partner else "Community E-Cart #2",
            },
            "analytics": analytics,
        })

    @app.post("/api/sync")
    @require_auth
    def api_sync() -> Any:
        payload = request.get_json(silent=True) or {}
        action = payload.get("action", "state_sync")
        user = session["user"]
        role = user["role"]

        if action == "publish_dish":
            if role not in ("chef", "admin"):
                return jsonify({"error": "Only Home Chefs can publish dishes"}), 403
            dish = payload.get("dish") or {}
            if not dish.get("name") or dish.get("price") is None:
                return jsonify({"error": "Dish name and price are required"}), 400
            avail_qty = max(0, int(dish.get("availableQty", 10)))
            max_daily_qty = max(avail_qty, int(dish.get("maxDailyQty", avail_qty or 15)))
            accept_preorder = bool(dish.get("acceptPreorder", False))
            mapped = resolve_food_category_mapping(
                str(dish["name"]).strip(),
                str(dish.get("food_type") or "").strip(),
                str(dish.get("category") or "").strip(),
                bool(dish.get("is_healthy")),
                str(dish.get("healthy_subcategory") or "").strip(),
            )
            is_healthy = mapped["is_healthy"]
            published_flag = bool(dish.get("published", True))
            new_dish = {
                "id": int(dish.get("id") or int(datetime.now(timezone.utc).timestamp() * 1000)),
                "name": str(dish["name"]).strip(),
                "description": str(dish.get("description") or "").strip(),
                "subtitle": (dish.get("subtitle") or dish.get("description") or "Homemade kitchen dish").strip(),
                "category": mapped["category"],
                "food_type": mapped["food_type"],
                "is_drink": mapped["is_drink"],
                "diet": dish.get("diet", "Veg"),
                "price": int(dish["price"]),
                "chef": user.get("kitchen_name") or dish.get("chef", "Priya's Home Kitchen"),
                "chef_email": user["email"],
                "flat": f"Flat {user.get('flat_no', 'A-204')}",
                "availableQty": avail_qty,
                "maxDailyQty": max_daily_qty,
                "available": avail_qty > 0 or accept_preorder,
                "published": published_flag,
                "is_special": bool(dish.get("is_special", False)),
                "acceptPreorder": accept_preorder,
                "preorderLimit": int(dish.get("preorderLimit", 20 if accept_preorder else 0)),
                "prep_time": str(dish.get("prep_time") or "").strip(),
                "rating": float(dish.get("rating", 0.0)),
                "img": str(dish.get("img") or "").strip(),
                "is_healthy": is_healthy,
                "healthy_subcategory": mapped["healthy_subcategory"],
                "ingredients": dish.get("ingredients") or [],
                "nutrition": dish.get("nutrition") or {},
                "protein_grams": str(dish.get("protein_grams") or "").strip(),
                "health_benefits": dish.get("health_benefits") or [],
                "ideal_for": str(dish.get("ideal_for") or "").strip(),
                "created_at": _utc_now_iso(),
            }
            dbm.collection("food_items").insert_one(new_dish)
            dbm.collection("food_inventory").insert_one({
                "dish_id": new_dish["id"],
                "dish_name": new_dish["name"],
                "chef": new_dish["chef"],
                "batch_qty": max_daily_qty,
                "remaining_qty": new_dish["availableQty"],
                "updated_at": _utc_now_iso(),
            })
            return jsonify({"ok": True, "dish": _clean_doc(new_dish)}), 201

        if action == "update_cart":
            if role not in ("customer", "admin"):
                return jsonify({"error": "Only customers can update cart"}), 403
            cart_items = payload.get("cart") or []
            dbm.collection("cart").update_one(
                {"user_email": user["email"]},
                {"$set": {"items": cart_items, "updated_at": _utc_now_iso()}},
                upsert=True,
            )
            return jsonify({"ok": True})

        if action == "place_order":
            if role not in ("customer", "admin"):
                return jsonify({"error": "Only customers can place orders"}), 403
            order_data = payload.get("order") or {}
            cart_items = payload.get("cart") or []
            if not cart_items:
                return jsonify({"error": "Your cart is empty. Please add food items before placing an order."}), 400
            method = order_data.get("paymentMethod", "UPI")

            # Verify dish availability and published status from centralized food_items collection
            validated_dishes: List[tuple] = []
            computed_subtotal = 0
            for item in cart_items:
                qty = max(1, int(item.get("qty", 1)))
                dish_id = item.get("id")
                dish_raw = _find_food_item(dbm, dish_id, str(item.get("name") or ""))
                if not dish_raw:
                    return jsonify({"error": f"{item.get('name', 'Selected food item')} is no longer in the menu."}), 400
                dish_doc = _normalize_dish_availability(dish_raw)
                if dish_doc.get("published", True) is False:
                    return jsonify({"error": f"{dish_doc['name']} is currently unpublished and cannot be ordered."}), 400
                curr_qty = int(dish_doc.get("availableQty", 0))
                can_preorder = bool(dish_doc.get("acceptPreorder", False))
                if dish_doc.get("available", True) is False or (not can_preorder and curr_qty <= 0):
                    return jsonify({"error": f"{dish_doc['name']} is currently unavailable (0 stock)."}), 400
                if not can_preorder and qty > curr_qty:
                    return jsonify({"error": f"Only {curr_qty} left for {dish_doc['name']}."}), 400
                computed_subtotal += int(dish_doc.get("price", 0)) * qty
                validated_dishes.append((item, qty, dish_doc))

            discount_val = max(0, int(order_data.get("discount", 0) or 0))
            raw_total = order_data.get("total")
            total = int(raw_total) if (raw_total is not None and int(raw_total) > 0) else max(0, computed_subtotal - discount_val)

            if method == "Wallet":
                cust = dbm.collection("customers").find_one({"email": user["email"]})
                if not cust and role == "admin":
                    cust = {
                        "email": user["email"],
                        "name": user.get("name", "Admin"),
                        "flat_no": user.get("flat_no", "Admin-01"),
                        "block": user.get("block", "Clubhouse"),
                        "wallet_balance": 2000,
                        "active_subscription": None,
                        "verified_resident": True,
                        "created_at": _utc_now_iso(),
                    }
                    dbm.collection("customers").insert_one(cust)
                bal = cust.get("wallet_balance", 0) if cust else 0
                if bal < total:
                    return jsonify({"error": "Insufficient Wallet Balance"}), 400
                dbm.collection("customers").update_one(
                    {"email": user["email"]},
                    {"$inc": {"wallet_balance": -total}},
                )

            structured_items = []
            updated_dishes = []
            for item, qty, dish_doc in validated_dishes:
                dish_id = dish_doc["id"]
                eff_qty = int(dish_doc.get("availableQty", 0))
                new_qty = max(0, eff_qty - qty)
                still_available = new_qty > 0 or bool(dish_doc.get("acceptPreorder", False))
                dbm.collection("food_items").update_one(
                    {"id": dish_id},
                    {"$set": {"availableQty": new_qty, "available": still_available, "updated_at": _utc_now_iso()}},
                )
                dbm.collection("food_inventory").update_one(
                    {"dish_id": dish_id},
                    {"$set": {"remaining_qty": new_qty, "updated_at": _utc_now_iso()}},
                    upsert=True,
                )
                updated_dish_doc = _clean_doc(_normalize_dish_availability(dbm.collection("food_items").find_one({"id": dish_id}) or dish_doc))
                updated_dishes.append(updated_dish_doc)
                structured_items.append({
                    "id": dish_id,
                    "name": dish_doc["name"],
                    "img": str(dish_doc.get("img") or "").strip(),
                    "qty": qty,
                    "price": int(dish_doc.get("price", 0)),
                    "subtotal": qty * int(dish_doc.get("price", 0)),
                    "category": dish_doc.get("category", ""),
                    "food_type": "Healthy" if dish_doc.get("is_healthy") else dish_doc.get("food_type", "Normal"),
                    "chef": dish_doc.get("chef", ""),
                    "chef_email": dish_doc.get("chef_email", ""),
                })

            commission_amt = round(total * 0.10)
            chef_net_amt = max(0, total - commission_amt)
            del_charge = int(order_data.get("delivery_charge", 25))
            del_comm_pct = int(order_data.get("delivery_commission_pct", 80))
            del_comm = int(order_data.get("delivery_commission", round(del_charge * del_comm_pct / 100)))
            cust_doc = dbm.collection("customers").find_one({"email": user["email"]})
            cust_addr = str(order_data.get("customerAddress") or (cust_doc.get("saved_address") if cust_doc else "") or "").strip()
            cust_phone = str(order_data.get("customerPhone") or "").strip()
            if cust_addr or cust_phone:
                cust_upd: Dict[str, Any] = {"updated_at": _utc_now_iso()}
                if cust_addr:
                    cust_upd["saved_address"] = cust_addr
                if cust_phone:
                    cust_upd["phone"] = cust_phone
                dbm.collection("customers").update_one({"email": user["email"]}, {"$set": cust_upd})
            fallback_flat = f"{user.get('block', 'Resident')}, {user.get('flat_no', '')}".strip(", ")
            delivery_loc = cust_addr or fallback_flat or "Community Delivery"
            placed_dt = datetime.now(timezone.utc)
            special_inst = str(order_data.get("special_instructions") or order_data.get("specialInstructions") or "").strip()
            first_dish_doc = validated_dishes[0][2] if validated_dishes else {}
            order_chef_info = _resolve_chef_for_chat(
                dbm,
                str(order_data.get("chef_email") or first_dish_doc.get("chef_email") or "").strip().lower(),
                str(order_data.get("chefName") or first_dish_doc.get("chef") or "").strip(),
                None,
            )
            order_chef_rec = _resolve_user_record(dbm, order_chef_info["email"], "chef")
            order_cust_id = _ensure_user_id(dbm, user)
            computed_summary = order_data.get("itemsSummary") or ", ".join(f"{it['qty']}x {it['name']}" for it in structured_items)
            new_order = {
                "id": order_data.get("id") or f"#GK{int(placed_dt.timestamp()) % 10000}",
                "customer_id": order_cust_id,
                "customerName": user.get("name", "Resident"),
                "customerEmail": user["email"],
                "customerFlat": delivery_loc,
                "customerAddress": delivery_loc,
                "customerPhone": cust_phone,
                "chef_id": order_chef_rec["user_id"],
                "chef_email": order_chef_info["email"],
                "chefName": order_data.get("chefName") or order_chef_info["name"] or "Priya's Home Kitchen",
                "pickupFlat": order_data.get("pickupFlat") or first_dish_doc.get("flat") or "Ground Floor Kitchen",
                "itemsSummary": computed_summary,
                "items": structured_items or (order_data.get("items") or []),
                "order_type": order_data.get("order_type", "regular"),
                "event_date": order_data.get("event_date"),
                "special_instructions": special_inst,
                "total": total,
                "platform_commission": commission_amt,
                "chef_net_earning": chef_net_amt,
                "delivery_charge": del_charge,
                "delivery_commission_pct": del_comm_pct,
                "delivery_commission": del_comm,
                "discount": int(order_data.get("discount", 0)),
                "paymentMethod": method,
                "paymentStatus": order_data.get("paymentStatus", "Paid via UPI QR"),
                "status": "Order Placed",
                "otp": "5914",
                "delivery_partner_id": "",
                "deliveryPartner": "",
                "deliveryPartnerEmail": "",
                "deliveryPartnerPhone": "",
                "estimated_delivery_time": "",
                "estimated_arrival_msg": "",
                "estimated_delivery": "15-20 mins",
                "order_date": placed_dt.strftime("%Y-%m-%d"),
                "order_time": placed_dt.strftime("%I:%M %p"),
                "created_at": placed_dt.isoformat(),
            }
            dbm.collection("orders").insert_one(new_order)
            order_conv = _upsert_order_conversation(dbm, "customer_chef", new_order)
            dbm.collection("notifications").insert_one({
                "role": "chef",
                "recipient_email": order_chef_info["email"],
                "title": f"New Order {new_order['id']}",
                "message": f"{new_order['customerName']} ({new_order['customerFlat']}) ordered {new_order['itemsSummary']}",
                "read": False,
                "created_at": _utc_now_iso(),
            })
            dbm.collection("payments").insert_one({
                "order_id": new_order["id"],
                "user_email": user["email"],
                "method": method,
                "amount": total,
                "status": new_order["paymentStatus"],
                "created_at": _utc_now_iso(),
            })
            dbm.collection("cart").update_one(
                {"user_email": user["email"]},
                {"$set": {"items": [], "updated_at": _utc_now_iso()}},
                upsert=True,
            )
            dbm.collection("marketing_analytics").update_one(
                {"metric_key": "dashboard_summary"},
                {"$inc": {"total_gross_revenue": total, "net_profit": int(total * 0.45)}},
            )
            dbm.collection("notifications").insert_one({
                "role": "delivery",
                "recipient_email": "arun.delivery@emeraldheights.in",
                "title": f"New Dispatch {new_order['id']}",
                "message": f"Deliver {new_order['itemsSummary']} to {new_order['customerFlat']}",
                "read": False,
                "created_at": _utc_now_iso(),
            })
            cust_after = dbm.collection("customers").find_one({"email": user["email"]})
            return jsonify({
                "ok": True,
                "order": _clean_doc(new_order),
                "conversation": order_conv,
                "updatedDishes": updated_dishes,
                "walletBalance": cust_after.get("wallet_balance", 2000) if cust_after else 2000,
            }), 201

        if action == "activate_subscription":
            if role not in ("customer", "admin"):
                return jsonify({"error": "Only customers can subscribe"}), 403
            plan = payload.get("plan")
            if not plan:
                return jsonify({"error": "Subscription plan is required"}), 400
            dbm.collection("customers").update_one(
                {"email": user["email"]},
                {"$set": {"active_subscription": plan, "updated_at": _utc_now_iso()}},
                upsert=True,
            )
            dbm.collection("marketing_analytics").update_one(
                {"metric_key": "dashboard_summary"},
                {"$inc": {"active_subscriptions": 1, "total_gross_revenue": int(plan.get("price", 0))}},
            )
            return jsonify({"ok": True, "activeSubscription": plan})

        if action == "update_order_status":
            if role not in ("chef", "delivery", "admin"):
                return jsonify({"error": "Insufficient permissions to update order status"}), 403
            order_id = payload.get("orderId")
            status = payload.get("status")
            if not order_id or not status:
                return jsonify({"error": "orderId and status are required"}), 400
            res = dbm.collection("orders").update_one(
                {"id": order_id},
                {"$set": {"status": status, "updated_at": _utc_now_iso()}},
            )
            if res.matched_count == 0:
                return jsonify({"error": "Order not found"}), 404
            return jsonify({"ok": True})

        if action == "update_delivery_state":
            if role not in ("delivery", "admin"):
                return jsonify({"error": "Only Delivery Partners can update dispatch state"}), 403
            updates: Dict[str, Any] = {"updated_at": _utc_now_iso()}
            if "online" in payload:
                updates["online"] = bool(payload["online"])
            if "stage" in payload:
                updates["delivery_stage"] = int(payload["stage"])
            if "kpi" in payload:
                updates["kpi"] = payload["kpi"]
            dbm.collection("delivery_partners").update_one(
                {"email": user["email"]},
                {"$set": updates},
                upsert=True,
            )
            if payload.get("stage") == 4:
                dbm.collection("orders").update_one(
                    {"id": payload.get("orderId", "#GK1025")},
                    {"$set": {"status": "Delivered", "updated_at": _utc_now_iso()}},
                )
            return jsonify({"ok": True})

        if action == "update_dish_stock":
            if role not in ("chef", "admin"):
                return jsonify({"error": "Only Home Chefs or Admin can update stock"}), 403
            dish_doc = _find_food_item(dbm, payload.get("dishId"), str(payload.get("dishName") or ""))
            if not dish_doc:
                return jsonify({"error": "Dish not found"}), 404
            dish_id = dish_doc["id"]
            qty = max(0, int(payload.get("availableQty", dish_doc.get("availableQty", 0)) or 0))
            max_daily = max(qty, int(payload.get("maxDailyQty", dish_doc.get("maxDailyQty", max(qty, 15))) or 15))
            accept_preorder = (
                bool(payload["acceptPreorder"])
                if "acceptPreorder" in payload
                else bool(dish_doc.get("acceptPreorder", False))
            )
            if "available" in payload:
                is_available = bool(_parse_bool_flag(payload["available"]))
                if is_available and qty <= 0 and not accept_preorder:
                    qty = max(10, int(dish_doc.get("maxDailyQty") or 10))
                elif not is_available:
                    accept_preorder = False
            else:
                is_available = qty > 0 or accept_preorder
            update_fields: Dict[str, Any] = {
                "availableQty": qty,
                "maxDailyQty": max_daily,
                "acceptPreorder": accept_preorder,
                "available": is_available,
                "updated_at": _utc_now_iso(),
            }
            if "is_special" in payload:
                update_fields["is_special"] = bool(payload["is_special"])
            if "published" in payload:
                update_fields["published"] = bool(payload["published"])
            if payload.get("price") is not None:
                update_fields["price"] = max(1, int(payload["price"]))
            dbm.collection("food_items").update_one({"id": dish_id}, {"$set": update_fields})
            dbm.collection("food_inventory").update_one(
                {"dish_id": dish_id},
                {"$set": {"batch_qty": max_daily, "remaining_qty": qty, "updated_at": _utc_now_iso()}},
                upsert=True,
            )
            updated_dish = _clean_doc(_normalize_dish_availability(dbm.collection("food_items").find_one({"id": dish_id}) or dish_doc))
            return jsonify({
                "ok": True,
                "dishId": dish_id,
                "dish": updated_dish,
                "price": update_fields.get("price", dish_doc.get("price")),
                "availableQty": qty,
                "maxDailyQty": max_daily,
                "available": is_available,
                "published": update_fields.get("published", dish_doc.get("published", True)),
                "acceptPreorder": accept_preorder,
            })

        if action == "chef_order_decision":
            if role not in ("chef", "admin"):
                return jsonify({"error": "Only Home Chefs or Admin can approve or reject orders"}), 403
            order_id = (payload.get("orderId") or "").strip()
            decision = (payload.get("decision") or "").strip().lower()
            reason = (payload.get("reason") or "").strip()
            if decision not in ("approve", "reject") or not order_id:
                return jsonify({"error": "orderId and decision (approve/reject) are required"}), 400
            order_doc = dbm.collection("orders").find_one({"id": order_id})
            if not order_doc:
                return jsonify({"error": "Order not found"}), 404
            new_status = "Order Accepted by Home Chef" if decision == "approve" else "Rejected by Home Chef"
            dbm.collection("orders").update_one(
                {"id": order_id},
                {"$set": {"status": new_status, "chef_decision": decision, "decision_reason": reason, "updated_at": _utc_now_iso()}},
            )
            if order_doc.get("customerEmail"):
                msg = (
                    f"Your order {order_id} was approved by {order_doc.get('chefName', 'Home Chef')}!"
                    if decision == "approve"
                    else f"Order {order_id} could not be accepted{': ' + reason if reason else '.'}"
                )
                dbm.collection("notifications").insert_one({
                    "role": "customer",
                    "recipient_email": order_doc["customerEmail"],
                    "title": f"Order {order_id} {'Approved' if decision == 'approve' else 'Rejected'}",
                    "message": msg,
                    "read": False,
                    "created_at": _utc_now_iso(),
                })
            if decision == "approve":
                dbm.collection("notifications").insert_one({
                    "role": "delivery",
                    "recipient_email": "arun.delivery@emeraldheights.in",
                    "title": f"Ready for Assignment: {order_id}",
                    "message": f"Chef approved {order_doc.get('itemsSummary', '')} for {order_doc.get('customerFlat', '')}.",
                    "read": False,
                    "created_at": _utc_now_iso(),
                })
            return jsonify({"ok": True, "orderId": order_id, "status": new_status, "decision": decision})

        if action == "delivery_accept_order":
            if role not in ("delivery", "admin"):
                return jsonify({"error": "Only Delivery Partners or Admin can accept deliveries"}), 403
            order_id = (payload.get("orderId") or "").strip()
            order_doc = dbm.collection("orders").find_one({"id": order_id})
            if not order_doc:
                return jsonify({"error": "Order not found"}), 404
            partner_doc = dbm.collection("delivery_partners").find_one({"email": user["email"]}) or {}
            partner_name = payload.get("partnerName") or partner_doc.get("name") or user.get("name", "Arun Kumar")
            partner_phone = payload.get("partnerPhone") or partner_doc.get("phone") or "+91 98409 11223"
            del_charge = max(0, int(payload.get("deliveryCharge", order_doc.get("delivery_charge", 25))))
            comm_pct = min(100, max(0, int(payload.get("commissionPct", order_doc.get("delivery_commission_pct", 80)))))
            del_comm = round(del_charge * comm_pct / 100)
            updates = {
                "status": "Delivery Partner Assigned",
                "delivery_partner_id": _ensure_user_id(dbm, user),
                "deliveryPartner": partner_name,
                "deliveryPartnerEmail": user["email"],
                "deliveryPartnerPhone": partner_phone,
                "delivery_charge": del_charge,
                "delivery_commission_pct": comm_pct,
                "delivery_commission": del_comm,
                "updated_at": _utc_now_iso(),
            }
            dbm.collection("orders").update_one({"id": order_id}, {"$set": updates})
            dbm.collection("delivery_partners").update_one(
                {"email": user["email"]},
                {"$set": {"current_order_id": order_id, "delivery_stage": 2, "updated_at": _utc_now_iso()}},
                upsert=True,
            )
            if order_doc.get("customerEmail"):
                dbm.collection("notifications").insert_one({
                    "role": "customer",
                    "recipient_email": order_doc["customerEmail"],
                    "title": f"Delivery Partner Assigned ({order_id})",
                    "message": f"{partner_name} ({partner_phone}) accepted your delivery assignment.",
                    "read": False,
                    "created_at": _utc_now_iso(),
                })
            updated = _clean_doc(dbm.collection("orders").find_one({"id": order_id}))
            _upsert_order_conversation(dbm, "customer_delivery", updated)
            _upsert_order_conversation(dbm, "delivery_chef", updated)
            return jsonify({"ok": True, "order": updated})

        if action == "delivery_update_charges":
            if role not in ("delivery", "admin"):
                return jsonify({"error": "Only Delivery Partners or Admin can update delivery charges"}), 403
            order_id = (payload.get("orderId") or "").strip()
            order_doc = dbm.collection("orders").find_one({"id": order_id})
            if not order_doc:
                return jsonify({"error": "Order not found"}), 404
            del_charge = max(0, int(payload.get("deliveryCharge", order_doc.get("delivery_charge", 25))))
            comm_pct = min(100, max(0, int(payload.get("commissionPct", order_doc.get("delivery_commission_pct", 80)))))
            if payload.get("deliveryCommission") is not None:
                del_comm = max(0, int(payload["deliveryCommission"]))
            else:
                del_comm = round(del_charge * comm_pct / 100)
            dbm.collection("orders").update_one(
                {"id": order_id},
                {"$set": {
                    "delivery_charge": del_charge,
                    "delivery_commission_pct": comm_pct,
                    "delivery_commission": del_comm,
                    "updated_at": _utc_now_iso(),
                }},
            )
            return jsonify({
                "ok": True,
                "orderId": order_id,
                "delivery_charge": del_charge,
                "delivery_commission_pct": comm_pct,
                "delivery_commission": del_comm,
            })

        if action == "delivery_pickup_order":
            if role not in ("delivery", "admin"):
                return jsonify({"error": "Only Delivery Partners or Admin can update pickup status"}), 403
            order_id = (payload.get("orderId") or "").strip()
            order_doc = dbm.collection("orders").find_one({"id": order_id})
            if not order_doc:
                return jsonify({"error": "Order not found"}), 404
            eta_time = (payload.get("etaTime") or "").strip()
            if not eta_time:
                eta_dt = datetime.now(timezone.utc) + timedelta(minutes=15)
                eta_time = eta_dt.strftime("%I:%M %p").lstrip("0")
            eta_msg = f"Your order is expected to arrive by {eta_time}."
            partner_doc = dbm.collection("delivery_partners").find_one({"email": user["email"]}) or {}
            partner_name = order_doc.get("deliveryPartner") or partner_doc.get("name") or user.get("name", "Arun Kumar")
            partner_phone = order_doc.get("deliveryPartnerPhone") or partner_doc.get("phone") or "+91 98409 11223"
            now_iso = _utc_now_iso()
            dbm.collection("orders").update_one(
                {"id": order_id},
                {"$set": {
                    "status": "Picked Up",
                    "delivery_partner_id": order_doc.get("delivery_partner_id") or _ensure_user_id(dbm, user),
                    "deliveryPartner": partner_name,
                    "deliveryPartnerEmail": order_doc.get("deliveryPartnerEmail") or user["email"],
                    "deliveryPartnerPhone": partner_phone,
                    "estimated_delivery_time": eta_time,
                    "estimated_arrival_msg": eta_msg,
                    "pickup_at": now_iso,
                    "updated_at": now_iso,
                }},
            )
            dbm.collection("delivery_partners").update_one(
                {"email": user["email"]},
                {"$set": {"current_order_id": order_id, "delivery_stage": 3, "updated_at": now_iso}},
                upsert=True,
            )
            if order_doc.get("customerEmail"):
                dbm.collection("notifications").insert_one({
                    "role": "customer",
                    "recipient_email": order_doc["customerEmail"],
                    "title": f"Order {order_id} Picked Up!",
                    "message": f"{partner_name} picked up your meal. {eta_msg}",
                    "read": False,
                    "created_at": now_iso,
                })
            updated = _clean_doc(dbm.collection("orders").find_one({"id": order_id}))
            _upsert_order_conversation(dbm, "customer_delivery", updated)
            _upsert_order_conversation(dbm, "delivery_chef", updated)
            return jsonify({"ok": True, "order": updated, "estimated_delivery_time": eta_time, "estimated_arrival_msg": eta_msg})

        if action == "delivery_mark_delivered":
            if role not in ("delivery", "admin"):
                return jsonify({"error": "Only Delivery Partners or Admin can complete delivery"}), 403
            order_id = (payload.get("orderId") or "").strip()
            otp_input = (payload.get("otp") or "").strip()
            order_doc = dbm.collection("orders").find_one({"id": order_id})
            if not order_doc:
                return jsonify({"error": "Order not found"}), 404
            if otp_input and otp_input != str(order_doc.get("otp") or "4821"):
                return jsonify({"error": f"Invalid OTP for {order_id}. Please check with resident."}), 400
            now_iso = _utc_now_iso()
            partner_doc = dbm.collection("delivery_partners").find_one({"email": user["email"]}) or {}
            partner_name = order_doc.get("deliveryPartner") or partner_doc.get("name") or user.get("name", "Arun Kumar")
            del_charge = int(order_doc.get("delivery_charge", 25))
            del_comm_pct = int(order_doc.get("delivery_commission_pct", 80))
            del_comm = int(order_doc.get("delivery_commission", round(del_charge * del_comm_pct / 100)))
            dbm.collection("orders").update_one(
                {"id": order_id},
                {"$set": {
                    "status": "Delivered",
                    "deliveryPartner": partner_name,
                    "deliveryPartnerEmail": order_doc.get("deliveryPartnerEmail") or user["email"],
                    "delivery_charge": del_charge,
                    "delivery_commission_pct": del_comm_pct,
                    "delivery_commission": del_comm,
                    "otp_verified": bool(otp_input),
                    "delivered_at": now_iso,
                    "estimated_arrival_msg": f"Delivered safely by {partner_name}.",
                    "updated_at": now_iso,
                }},
            )
            dbm.collection("delivery_partners").update_one(
                {"email": user["email"]},
                {"$set": {"delivery_stage": 4, "updated_at": now_iso}},
                upsert=True,
            )
            if order_doc.get("customerEmail"):
                dbm.collection("notifications").insert_one({
                    "role": "customer",
                    "recipient_email": order_doc["customerEmail"],
                    "title": f"Order {order_id} Delivered!",
                    "message": f"Your order {order_id} was delivered by {partner_name}. Please share your rating!",
                    "read": False,
                    "created_at": now_iso,
                })
            updated = _clean_doc(dbm.collection("orders").find_one({"id": order_id}))
            return jsonify({"ok": True, "order": updated, "delivery_commission": del_comm})

        if action == "send_chat_message":
            raw_channel = (payload.get("channel") or "customer_delivery").strip().lower()
            channel = "customer_support" if raw_channel == "customer_admin" else raw_channel
            order_id = (payload.get("orderId") or ("SUPPORT" if channel == "customer_support" else "#GK1025")).strip()
            message = (payload.get("message") or "").strip()
            if channel not in ("customer_chef", "customer_delivery", "delivery_chef", "customer_support"):
                return jsonify({"error": "Invalid chat channel."}), 400
            order_doc = dbm.collection("orders").find_one({"id": order_id}) if order_id and order_id not in ("SUPPORT", "GENERAL") else None
            sender_email_low = user["email"].strip().lower()
            sender_uid = _ensure_user_id(dbm, user)

            if role == "chef":
                if channel == "delivery_chef":
                    if not order_doc or not str(order_doc.get("deliveryPartnerEmail") or "").strip():
                        return jsonify({"error": "Home Chefs can only message an Assigned Delivery Partner for a specific order."}), 403
                elif channel != "customer_chef":
                    return jsonify({"error": "Home Chefs can only message Customers or Assigned Delivery Partners."}), 403
            elif role == "customer" and channel not in ("customer_chef", "customer_delivery", "customer_support"):
                return jsonify({"error": "Customers can only message Home Chef, Assigned Delivery Partner, or Support."}), 403
            elif role == "delivery" and channel not in ("customer_delivery", "delivery_chef"):
                return jsonify({"error": "Delivery Partners can only message Customers or Home Chefs for assigned orders."}), 403
            if not message:
                return jsonify({"error": "Message text is required."}), 400

            # Enforce strict per-order participant authorization using authenticated user_id/email
            if order_doc:
                ord_cust_em = str(order_doc.get("customerEmail") or "").strip().lower()
                ord_chef_em = str(order_doc.get("chef_email") or "").strip().lower()
                ord_chef_nm = str(order_doc.get("chefName") or "").strip().lower()
                ord_del_em = str(order_doc.get("deliveryPartnerEmail") or "").strip().lower()
                if role == "customer" and ord_cust_em and ord_cust_em != sender_email_low:
                    return jsonify({"error": "Unauthorized: you can only access chat for your own orders."}), 403
                if role == "chef":
                    chef_k = str(user.get("kitchen_name") or "").strip().lower()
                    if ord_chef_em and ord_chef_em != sender_email_low:
                        return jsonify({"error": "Unauthorized: order belongs to another Home Chef."}), 403
                    if not ord_chef_em and ord_chef_nm and chef_k and ord_chef_nm != chef_k:
                        return jsonify({"error": "Unauthorized: order belongs to another Home Chef."}), 403
                if role == "delivery":
                    if ord_del_em and ord_del_em != sender_email_low:
                        return jsonify({"error": "Unauthorized: order is assigned to another Delivery Partner."}), 403
                    if channel == "customer_delivery" and not ord_del_em:
                        return jsonify({"error": "Accept delivery assignment before chatting directly with customer."}), 403

            customer_email = (
                sender_email_low
                if role == "customer"
                else (
                    payload.get("customerEmail")
                    or (order_doc.get("customerEmail") if order_doc else "")
                    or payload.get("recipientEmail")
                    or ""
                ).strip().lower()
            )
            cust_rec = _resolve_user_record(dbm, customer_email, "customer") if customer_email else {"user_id": "", "email": "", "name": "Customer", "avatar": ""}
            chef_email_val = ""
            chef_name_val = ""
            chef_uid_val = ""
            chef_avatar_val = ""
            if channel in ("customer_chef", "delivery_chef"):
                if role == "chef":
                    chef_info = _resolve_chef_for_chat(
                        dbm,
                        sender_email_low,
                        user.get("kitchen_name") or user.get("name", ""),
                        order_doc,
                    )
                else:
                    chef_info = _resolve_chef_for_chat(
                        dbm,
                        str(payload.get("chefEmail") or (order_doc.get("chef_email") if order_doc else "") or "").strip().lower(),
                        str(payload.get("chefName") or (order_doc.get("chefName") if order_doc else "") or "").strip(),
                        order_doc,
                    )
                chef_rec = _resolve_user_record(dbm, chef_info["email"], "chef")
                chef_email_val = chef_rec["email"]
                chef_name_val = chef_rec["kitchen_name"] or chef_info["name"]
                chef_uid_val = chef_rec["user_id"]
                chef_avatar_val = chef_rec["avatar"]

            del_email_val = ""
            del_uid_val = ""
            del_name_val = ""
            del_avatar_val = ""
            if channel in ("customer_delivery", "delivery_chef"):
                del_email_val = (
                    sender_email_low if role == "delivery"
                    else str((order_doc or {}).get("deliveryPartnerEmail") or payload.get("deliveryPartnerEmail") or "").strip().lower()
                )
                if del_email_val:
                    del_rec = _resolve_user_record(dbm, del_email_val, "delivery")
                    del_uid_val = del_rec["user_id"]
                    del_name_val = del_rec["name"]
                    del_avatar_val = del_rec["avatar"]

            # Determine explicit receiver metadata
            if channel == "customer_chef":
                if role == "customer":
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = chef_uid_val, chef_email_val, chef_name_val, chef_avatar_val, "chef"
                else:
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = cust_rec["user_id"], cust_rec["email"], cust_rec["name"], cust_rec["avatar"], "customer"
            elif channel == "customer_delivery":
                if role == "customer":
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = del_uid_val, del_email_val, (del_name_val or "Delivery Partner"), del_avatar_val, "delivery"
                else:
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = cust_rec["user_id"], cust_rec["email"], cust_rec["name"], cust_rec["avatar"], "customer"
            elif channel == "delivery_chef":
                if role == "delivery":
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = chef_uid_val, chef_email_val, chef_name_val, chef_avatar_val, "chef"
                else:
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = del_uid_val, del_email_val, (del_name_val or "Delivery Partner"), del_avatar_val, "delivery"
            else:
                if role == "customer":
                    adm_doc = dbm.collection("users").find_one({"role": "admin"}) or {"email": "admin@emeraldheights.in", "name": "Emerald Heights Admin", "role": "admin"}
                    adm_rec = _resolve_user_record(dbm, adm_doc.get("email", "admin@emeraldheights.in"), "admin")
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = adm_rec["user_id"], adm_rec["email"], adm_rec["name"], adm_rec["avatar"], "admin"
                else:
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = cust_rec["user_id"], cust_rec["email"], cust_rec["name"], cust_rec["avatar"], "customer"

            conv_doc = _upsert_order_conversation(
                dbm,
                channel,
                order_doc or {"id": order_id, "customerEmail": customer_email, "chef_email": chef_email_val, "chefName": chef_name_val, "deliveryPartnerEmail": del_email_val, "itemsSummary": "Order Conversation" if order_id != "GENERAL" else "General Kitchen Inquiry"},
                last_message=message,
                extra_cust_email=customer_email,
                extra_chef_email=chef_email_val,
                extra_chef_name=chef_name_val,
            )
            sender_avatar = _ensure_persistent_user_avatar(dbm, user)
            now_iso, msg_date_str, msg_time_str = _format_msg_date_time()
            sender_display_name = user.get("kitchen_name") if role == "chef" and user.get("kitchen_name") else user.get("name", "Resident")
            chat_doc = {
                "conversation_id": conv_doc["conversation_id"],
                "order_id": order_id,
                "channel": channel,
                "food_summary": conv_doc.get("food_summary", ""),
                "customer_id": cust_rec["user_id"] if channel != "delivery_chef" else "",
                "customer_email": customer_email if channel != "delivery_chef" else "",
                "chef_id": chef_uid_val,
                "chef_email": chef_email_val,
                "chef_name": chef_name_val,
                "delivery_partner_id": del_uid_val,
                "delivery_partner_email": del_email_val,
                "sender_id": sender_uid,
                "sender_role": role,
                "sender_name": sender_display_name,
                "sender_email": sender_email_low,
                "sender_avatar": sender_avatar,
                "receiver_id": receiver_id,
                "receiver_role": receiver_role,
                "receiver_name": receiver_name,
                "receiver_email": receiver_email,
                "receiver_avatar": receiver_avatar,
                "recipient_email": receiver_email,
                "message": message,
                "message_date": msg_date_str,
                "message_time": msg_time_str,
                "cleared_by": [],
                "created_at": now_iso,
            }
            dbm.collection("chat_messages").insert_one(chat_doc)
            if channel == "customer_support":
                target_role = "admin" if role == "customer" else "customer"
                notif_title = f"Support Chat ({chat_doc['sender_name']})" if target_role == "admin" else "Reply from Admin Support"
                notif_recipient = "" if target_role == "admin" else receiver_email
            elif channel == "delivery_chef":
                target_role = "chef" if role == "delivery" else "delivery"
                notif_title = f"Dispatch Coordination ({order_id})"
                notif_recipient = receiver_email
            else:
                target_role = (
                    "chef" if (role == "customer" and channel == "customer_chef")
                    else "delivery" if (role == "customer" and channel == "customer_delivery")
                    else "customer"
                )
                notif_title = f"New Chat ({order_id})"
                notif_recipient = receiver_email or customer_email
            dbm.collection("notifications").insert_one({
                "role": target_role,
                "recipient_email": notif_recipient,
                "title": notif_title,
                "message": f"{chat_doc['sender_name']}: {message[:90]}",
                "read": False,
                "created_at": now_iso,
            })
            return jsonify({"ok": True, "chatMessage": _clean_doc(chat_doc), "conversation": conv_doc}), 201

        if action == "update_chef_availability":
            if role not in ("chef", "admin"):
                return jsonify({"error": "Only Home Chefs or Admin can update chef availability"}), 403
            status_val = (payload.get("status") or "available").strip().lower()
            if status_val not in ("available", "busy", "unavailable"):
                return jsonify({"error": "Status must be available, busy, or unavailable"}), 400
            target_email = (payload.get("email") or user["email"]).strip().lower()
            dbm.collection("chefs").update_one(
                {"email": target_email},
                {"$set": {"availability_status": status_val, "updated_at": _utc_now_iso()}},
            )
            return jsonify({"ok": True, "email": target_email, "availability_status": status_val})

        if action == "delete_dish":
            if role not in ("chef", "admin"):
                return jsonify({"error": "Only Home Chefs or Admin can remove dishes"}), 403
            dish_id = int(payload.get("dishId"))
            dbm.collection("food_items").delete_one({"id": dish_id})
            dbm.collection("food_inventory").delete_one({"dish_id": dish_id})
            return jsonify({"ok": True, "dishId": dish_id})

        if action == "log_waste":
            if role not in ("chef", "admin"):
                return jsonify({"error": "Only Home Chefs or Admin can log batch waste"}), 403
            prepared = max(0, int(payload.get("preparedQty", 0)))
            sold = max(0, int(payload.get("soldQty", 0)))
            leftover = max(0, prepared - sold)
            record = {
                "dish_id": payload.get("dishId"),
                "dish_name": (payload.get("dishName") or "Homemade Batch").strip(),
                "chef_name": user.get("kitchen_name") or payload.get("chefName") or "Priya's Home Kitchen",
                "prepared_qty": prepared,
                "sold_qty": sold,
                "leftover_qty": leftover,
                "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "created_at": _utc_now_iso(),
            }
            dbm.collection("food_waste_records").insert_one(record)
            return jsonify({"ok": True, "record": _clean_doc(record)}), 201

        if action == "submit_review":
            if role not in ("customer", "admin"):
                return jsonify({"error": "Only customers or admin can submit reviews"}), 403
            order_id = (payload.get("orderId") or "").strip()
            order_doc = dbm.collection("orders").find_one({"id": order_id}) if order_id else None
            comment = (payload.get("comment") or "").strip()
            delivery_comment = (payload.get("deliveryComment") or "").strip()
            has_food_rating = payload.get("rating") is not None or payload.get("foodQualityRating") is not None
            delivery_rating_raw = payload.get("deliveryRating")
            if not comment and not delivery_comment and payload.get("rating") is None and delivery_rating_raw is None:
                return jsonify({"error": "Review feedback or rating is required"}), 400
            rating = min(5.0, max(1.0, float(payload.get("rating", 5)))) if (comment or has_food_rating) else None
            delivery_rating = (
                min(5.0, max(1.0, float(delivery_rating_raw)))
                if delivery_rating_raw is not None
                else None
            )
            food_quality_rating = (
                min(5.0, max(1.0, float(payload.get("foodQualityRating"))))
                if payload.get("foodQualityRating") is not None
                else rating
            )
            taste_rating = (
                min(5.0, max(1.0, float(payload.get("tasteRating"))))
                if payload.get("tasteRating") is not None
                else rating
            )
            packaging_rating = (
                min(5.0, max(1.0, float(payload.get("packagingRating"))))
                if payload.get("packagingRating") is not None
                else rating
            )
            del_behaviour_rating = (
                min(5.0, max(1.0, float(payload.get("deliveryBehaviourRating"))))
                if payload.get("deliveryBehaviourRating") is not None
                else delivery_rating
            )
            del_pkg_rating = (
                min(5.0, max(1.0, float(payload.get("deliveryPackagingRating"))))
                if payload.get("deliveryPackagingRating") is not None
                else delivery_rating
            )
            review_doc = {
                "order_id": order_id,
                "dish_id": payload.get("dishId"),
                "dish_name": (payload.get("dishName") or (order_doc.get("itemsSummary") if order_doc else "") or "").strip(),
                "chef_name": (payload.get("chefName") or (order_doc.get("chefName") if order_doc else "") or "").strip(),
                "customer_name": user.get("name", "Resident"),
                "customer_email": user.get("email", ""),
                "rating": rating if rating is not None else (delivery_rating or 5.0),
                "food_rating": rating,
                "food_quality_rating": food_quality_rating,
                "taste_rating": taste_rating,
                "packaging_rating": packaging_rating,
                "comment": comment,
                "delivery_rating": delivery_rating,
                "delivery_behaviour_rating": del_behaviour_rating,
                "delivery_packaging_rating": del_pkg_rating,
                "delivery_comment": delivery_comment,
                "delivery_partner_name": (order_doc.get("deliveryPartner") if order_doc else None) or payload.get("deliveryPartner") or "",
                "delivery_partner_email": (order_doc.get("deliveryPartnerEmail") if order_doc else None) or payload.get("deliveryPartnerEmail") or "",
                "feedback_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "created_at": _utc_now_iso(),
            }
            dbm.collection("reviews").insert_one(review_doc)
            if order_id:
                ord_updates: Dict[str, Any] = {}
                if rating is not None or comment:
                    ord_updates["reviewed"] = True
                    ord_updates["customerRating"] = rating
                if delivery_rating is not None or delivery_comment:
                    ord_updates["delivery_reviewed"] = True
                    ord_updates["delivery_rating"] = delivery_rating
                if ord_updates:
                    dbm.collection("orders").update_one({"id": order_id}, {"$set": ord_updates})
            return jsonify({"ok": True, "review": _clean_doc(review_doc)}), 201

        if action == "reply_review":
            if role not in ("chef", "admin"):
                return jsonify({"error": "Only Home Chefs or Admin can reply to reviews"}), 403
            reply_text = (payload.get("reply") or "").strip()
            order_id = (payload.get("orderId") or "").strip()
            if not reply_text:
                return jsonify({"error": "Reply text is required"}), 400
            filt: Dict[str, Any] = {"order_id": order_id} if order_id else {"customer_name": payload.get("customerName", "")}
            res = dbm.collection("reviews").update_one(
                filt,
                {"$set": {"chef_reply": reply_text, "replied_at": _utc_now_iso()}},
            )
            if res.matched_count == 0:
                return jsonify({"error": "Review not found"}), 404
            return jsonify({"ok": True, "orderId": order_id, "chef_reply": reply_text})

        if action == "verify_delivery_otp":
            if role not in ("delivery", "admin"):
                return jsonify({"error": "Only Delivery Partners or Admin can verify OTP"}), 403
            order_id = (payload.get("orderId") or "").strip()
            otp_input = (payload.get("otp") or "").strip()
            order_doc = dbm.collection("orders").find_one({"id": order_id})
            if not order_doc:
                return jsonify({"error": "Order not found"}), 404
            expected_otp = str(order_doc.get("otp") or "4821")
            if otp_input != expected_otp:
                return jsonify({"error": f"Invalid OTP for {order_id}. Please check with resident."}), 400
            dbm.collection("orders").update_one(
                {"id": order_id},
                {"$set": {"status": "Order Delivered", "otp_verified": True, "updated_at": _utc_now_iso()}},
            )
            dbm.collection("delivery_partners").update_one(
                {"email": user["email"]},
                {"$set": {"delivery_stage": 4, "updated_at": _utc_now_iso()}},
            )
            dbm.collection("notifications").insert_one({
                "role": "customer",
                "recipient_email": order_doc.get("customerEmail", ""),
                "title": f"Order {order_id} Delivered",
                "message": "Your meal has been delivered safely with OTP verification.",
                "read": False,
                "created_at": _utc_now_iso(),
            })
            return jsonify({"ok": True, "orderId": order_id, "status": "Order Delivered"})

        if action == "mark_notifications_read":
            for n in dbm.collection("notifications").find(
                {"$or": [{"recipient_email": user["email"]}, {"role": role}]}
            ):
                dbm.collection("notifications").update_one(
                    {"_id": n["_id"]},
                    {"$set": {"read": True}},
                )
            return jsonify({"ok": True})

        return jsonify({"ok": True, "action": action})

    @app.get("/api/dishes")
    def list_dishes() -> Any:
        user = session.get("user")
        all_dishes = [_normalize_dish_availability(d) for d in _clean_docs(dbm.collection("food_items").find({}).sort("id", 1))]
        if not user or user["role"] == "customer":
            all_dishes = [d for d in all_dishes if d.get("published", True) is not False]
        elif user["role"] == "chef":
            kname = user.get("kitchen_name") or ""
            all_dishes = [
                d for d in all_dishes
                if not kname or not d.get("chef") or d.get("chef") == kname or d.get("chef_email") == user["email"]
            ]
        return jsonify({"dishes": all_dishes})

    @app.post("/api/dishes")
    @require_roles("chef", "admin")
    def create_dish() -> Any:
        payload = request.get_json(silent=True) or {}
        if not payload.get("name") or payload.get("price") is None:
            return jsonify({"error": "Dish name and price are required"}), 400
        user = session["user"]
        avail_qty = max(0, int(payload.get("availableQty", 10)))
        accept_preorder = bool(payload.get("acceptPreorder", False))
        mapped = resolve_food_category_mapping(
            str(payload["name"]).strip(),
            str(payload.get("food_type") or "").strip(),
            str(payload.get("category") or "").strip(),
            bool(payload.get("is_healthy", False)),
            str(payload.get("healthy_subcategory") or "").strip(),
        )
        new_dish = {
            "id": int(payload.get("id") or int(datetime.now(timezone.utc).timestamp() * 1000)),
            "name": str(payload["name"]).strip(),
            "description": str(payload.get("description") or "").strip(),
            "category": mapped["category"],
            "food_type": mapped["food_type"],
            "is_drink": mapped["is_drink"],
            "diet": payload.get("diet", "Veg"),
            "price": int(payload["price"]),
            "chef": user.get("kitchen_name") or payload.get("chef", "Priya's Home Kitchen"),
            "chef_email": user["email"],
            "flat": f"Flat {user.get('flat_no', 'A-204')}",
            "availableQty": avail_qty,
            "maxDailyQty": max(avail_qty, int(payload.get("maxDailyQty", avail_qty or 15))),
            "available": avail_qty > 0 or accept_preorder,
            "published": bool(payload.get("published", True)),
            "acceptPreorder": accept_preorder,
            "prep_time": str(payload.get("prep_time") or "").strip(),
            "rating": float(payload.get("rating", 0.0)),
            "img": payload.get("img", ""),
            "is_healthy": mapped["is_healthy"],
            "healthy_subcategory": mapped["healthy_subcategory"],
            "ingredients": payload.get("ingredients") or [],
            "nutrition": payload.get("nutrition") or {},
            "protein_grams": str(payload.get("protein_grams") or "").strip(),
            "health_benefits": payload.get("health_benefits") or [],
            "ideal_for": str(payload.get("ideal_for") or "").strip(),
            "created_at": _utc_now_iso(),
        }
        dbm.collection("food_items").insert_one(new_dish)
        return jsonify({"ok": True, "dish": _clean_doc(new_dish)}), 201

    @app.get("/api/orders")
    @require_auth
    def list_orders() -> Any:
        user = session["user"]
        if user["role"] == "customer":
            docs = _clean_docs(dbm.collection("orders").find({"customerEmail": user["email"]}))
        elif user["role"] == "chef":
            docs = _filter_orders_for_chef(dbm, user)
        else:
            docs = _clean_docs(dbm.collection("orders").find({}))
        return jsonify({"orders": docs})

    @app.patch("/api/orders/<order_id>/status")
    @require_roles("chef", "delivery", "admin")
    def patch_order_status(order_id: str) -> Any:
        payload = request.get_json(silent=True) or {}
        status = payload.get("status")
        if not status:
            return jsonify({"error": "status is required"}), 400
        res = dbm.collection("orders").update_one(
            {"id": order_id},
            {"$set": {"status": status, "updated_at": _utc_now_iso()}},
        )
        if res.matched_count == 0:
            return jsonify({"error": "Order not found"}), 404
        return jsonify({"ok": True, "id": order_id, "status": status})

    @app.post("/api/search/parse")
    def smart_search_parse() -> Any:
        payload = request.get_json(silent=True) or {}
        query = payload.get("query", "")
        return jsonify(parse_craving_with_groq(query))

    @app.get("/api/analytics")
    @require_roles("chef", "admin")
    def get_analytics() -> Any:
        summary = _clean_doc(dbm.collection("marketing_analytics").find_one({"metric_key": "dashboard_summary"}))
        return jsonify({"analytics": summary})

    @app.get("/api/reviews")
    def list_reviews() -> Any:
        return jsonify({"reviews": _clean_docs(dbm.collection("reviews").find({}))})

    @app.get("/api/notifications")
    @require_auth
    def list_notifications() -> Any:
        user = session["user"]
        items = _clean_docs(
            dbm.collection("notifications").find(
                {"$or": [{"recipient_email": user["email"]}, {"role": user["role"]}]}
            )
        )
        return jsonify({"notifications": items})

    @app.get("/api/admin/overview")
    @require_roles("admin")
    def admin_overview() -> Any:
        return jsonify({
            "users": _clean_docs(dbm.collection("users").find({}, {"password_hash": 0})),
            "customers": _clean_docs(dbm.collection("customers").find({})),
            "chefs": _clean_docs(dbm.collection("chefs").find({})),
            "deliveryPartners": _clean_docs(dbm.collection("delivery_partners").find({})),
            "promotions": _clean_docs(dbm.collection("promotions").find({}).sort("id", 1)),
            "campaigns": _clean_docs(dbm.collection("marketing_campaigns").find({})),
            "wasteRecords": _clean_docs(dbm.collection("food_waste_records").find({})),
            "reviews": _clean_docs(dbm.collection("reviews").find({})),
            "payments": _clean_docs(dbm.collection("payments").find({})),
        })

    @app.post("/api/admin/promotions")
    @require_roles("admin")
    def admin_create_promotion() -> Any:
        payload = request.get_json(silent=True) or {}
        title = (payload.get("title") or "").strip()
        code = (payload.get("code") or "").strip().upper()
        discount = int(payload.get("discount", 10))
        if not title or not code or discount <= 0 or discount > 90:
            return jsonify({"error": "Valid title, code, and discount (1-90%) are required"}), 400
        if dbm.collection("promotions").find_one({"code": code}):
            return jsonify({"error": "Promo code already exists"}), 409
        existing = list(dbm.collection("promotions").find({}))
        next_id = max((int(p.get("id", 0)) for p in existing), default=0) + 1
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        promo = {
            "id": next_id,
            "title": title,
            "description": (payload.get("description") or f"Limited-period {title} offer inside Emerald Heights.").strip(),
            "discount": discount,
            "code": code,
            "festival_month": int(payload.get("festival_month") or datetime.now(timezone.utc).month),
            "collection_category": payload.get("collection_category", "All"),
            "start_date": payload.get("start_date") or today_str,
            "end_date": payload.get("end_date") or f"{datetime.now(timezone.utc).year}-12-31",
            "bg": payload.get("bg", "linear-gradient(135deg,#0F3D2E,#0A2B20)"),
            "active": True,
        }
        dbm.collection("promotions").insert_one(promo)
        dbm.collection("marketing_campaigns").insert_one({
            "id": f"camp-{code.lower()}",
            "name": title,
            "promo_code": code,
            "channel": "Admin Promo Studio",
            "status": "Active",
            "conversions": 0,
        })
        return jsonify({"ok": True, "promotion": _clean_doc(promo)}), 201

    @app.patch("/api/admin/promotions/<int:promo_id>")
    @require_roles("admin")
    def admin_toggle_promotion(promo_id: int) -> Any:
        promo = dbm.collection("promotions").find_one({"id": promo_id})
        if not promo:
            return jsonify({"error": "Promotion not found"}), 404
        new_active = not bool(promo.get("active", True))
        dbm.collection("promotions").update_one(
            {"id": promo_id},
            {"$set": {"active": new_active, "manual_override": True}},
        )
        return jsonify({"ok": True, "id": promo_id, "active": new_active})

    @app.get("/api/promotions/active")
    def get_active_promotions() -> Any:
        return jsonify({
            "month": datetime.now(timezone.utc).strftime("%B"),
            "promotions": _sync_dynamic_festival_promotions(dbm),
        })

    @app.post("/api/promotions/validate")
    def validate_coupon() -> Any:
        payload = request.get_json(silent=True) or {}
        code = (payload.get("code") or "").strip().upper()
        if not code:
            return jsonify({"error": "Coupon code is required"}), 400
        active_promos = _sync_dynamic_festival_promotions(dbm)
        match = next((p for p in active_promos if str(p.get("code", "")).upper() == code), None)
        if not match:
            return jsonify({"error": f"Coupon '{code}' is invalid or expired."}), 404
        return jsonify({"ok": True, "promotion": match})

    @app.patch("/api/customer/profile")
    @require_roles("customer", "admin")
    def update_customer_profile() -> Any:
        payload = request.get_json(silent=True) or {}
        user = session["user"]
        existing_cust = dbm.collection("customers").find_one({"email": user["email"]}) or {}
        name = (payload.get("name") or existing_cust.get("name") or user.get("name") or "").strip()
        phone = (payload.get("phone") if payload.get("phone") is not None else existing_cust.get("phone") or "").strip()
        block = (payload.get("block") or existing_cust.get("block") or user.get("block") or "Block B").strip()
        flat_no = (payload.get("flat_no") or existing_cust.get("flat_no") or user.get("flat_no") or "").strip()
        saved_address = (
            payload.get("saved_address")
            or existing_cust.get("saved_address")
            or f"{block}, Flat {flat_no}, Emerald Heights"
        ).strip()
        profile_picture = (
            payload.get("profile_picture")
            if payload.get("profile_picture") is not None
            else existing_cust.get("profile_picture") or user.get("profile_picture") or ""
        ).strip()
        diet_preference = (
            payload.get("diet_preference")
            if payload.get("diet_preference") is not None
            else existing_cust.get("diet_preference") or "Veg & Non-Veg"
        ).strip()
        spice_preference = (
            payload.get("spice_preference")
            if payload.get("spice_preference") is not None
            else existing_cust.get("spice_preference") or "Medium"
        ).strip()
        delivery_notes = (
            payload.get("delivery_notes")
            if payload.get("delivery_notes") is not None
            else existing_cust.get("delivery_notes") or ""
        ).strip()

        wallet_topup = 0
        if payload.get("wallet_topup") is not None:
            try:
                wallet_topup = max(0, int(payload.get("wallet_topup") or 0))
            except (TypeError, ValueError):
                return jsonify({"error": "Invalid wallet top-up amount."}), 400
            if wallet_topup > 25000:
                return jsonify({"error": "Single top-up cannot exceed ₹25,000."}), 400

        cur_user_doc = dbm.collection("users").find_one({"email": user["email"]}) or {}
        current_wallet = int(
            existing_cust.get("wallet_balance", cur_user_doc.get("wallet_balance", user.get("wallet_balance", 2000))) or 0
        )
        new_wallet = current_wallet + wallet_topup

        user_updates: Dict[str, Any] = {
            "name": name,
            "block": block,
            "flat_no": flat_no,
            "wallet_balance": new_wallet,
            "updated_at": _utc_now_iso(),
        }
        if profile_picture:
            user_updates["profile_picture"] = profile_picture

        dbm.collection("users").update_one(
            {"email": user["email"]},
            {"$set": user_updates},
        )
        dbm.collection("customers").update_one(
            {"email": user["email"]},
            {"$set": {
                "name": name,
                "phone": phone,
                "block": block,
                "flat_no": flat_no,
                "saved_address": saved_address,
                "profile_picture": profile_picture,
                "diet_preference": diet_preference,
                "spice_preference": spice_preference,
                "delivery_notes": delivery_notes,
                "wallet_balance": new_wallet,
                "updated_at": _utc_now_iso(),
            }},
            upsert=True,
        )
        updated_user = dict(user)
        updated_user.update({
            "name": name,
            "block": block,
            "flat_no": flat_no,
            "wallet_balance": new_wallet,
        })
        if profile_picture:
            updated_user["profile_picture"] = profile_picture
        session["user"] = updated_user
        profile = _clean_doc(dbm.collection("customers").find_one({"email": user["email"]}))
        return jsonify({
            "ok": True,
            "user": updated_user,
            "profile": profile,
            "walletBalance": new_wallet,
        })

    @app.post("/api/orders/<order_id>/cancel")
    @require_roles("customer", "admin")
    def cancel_order(order_id: str) -> Any:
        user = session["user"]
        order_doc = dbm.collection("orders").find_one({"id": order_id})
        if not order_doc:
            return jsonify({"error": "Order not found"}), 404
        if user["role"] == "customer" and order_doc.get("customerEmail") != user["email"]:
            return jsonify({"error": "Forbidden"}), 403
        if order_doc.get("status") in ("Out for Delivery", "Order Delivered", "Delivered"):
            return jsonify({"error": "Order cannot be cancelled after dispatch."}), 400
        dbm.collection("orders").update_one(
            {"id": order_id},
            {"$set": {"status": "Cancelled", "updated_at": _utc_now_iso()}},
        )
        return jsonify({"ok": True, "id": order_id, "status": "Cancelled"})

    @app.patch("/api/admin/users/toggle")
    @require_roles("admin")
    def admin_toggle_user() -> Any:
        payload = request.get_json(silent=True) or {}
        email = (payload.get("email") or "").strip().lower()
        user_doc = dbm.collection("users").find_one({"email": email})
        if not user_doc:
            return jsonify({"error": "User not found"}), 404
        new_active = not bool(user_doc.get("active", True))
        dbm.collection("users").update_one({"email": email}, {"$set": {"active": new_active}})
        return jsonify({"ok": True, "email": email, "active": new_active})

    @app.get("/api/chef/insights")
    @require_roles("chef", "admin")
    def get_chef_insights() -> Any:
        user = session["user"]
        kitchen_name = "" if user["role"] == "admin" else (user.get("kitchen_name") or "")
        chef_doc = _clean_doc(dbm.collection("chefs").find_one({"email": user["email"]}))
        insights = _compute_chef_insights(dbm, kitchen_name)
        return jsonify({
            "availability_status": chef_doc.get("availability_status", "available") if chef_doc else "available",
            **insights,
        })

    @app.get("/api/admin/insights")
    @require_roles("admin")
    def get_admin_insights() -> Any:
        return jsonify(_compute_admin_insights(dbm))

    @app.get("/api/chef/subscriptions")
    @require_roles("chef", "admin")
    def get_chef_subscriptions() -> Any:
        user = session["user"]
        plans = _clean_docs(dbm.collection("subscription_plans").find({}).sort("duration_days", 1))
        filt = {} if user["role"] == "admin" else {"chef_email": user["email"]}
        history = sorted(
            [_enrich_chef_subscription(s, dbm) for s in dbm.collection("chef_subscriptions").find(filt)],
            key=lambda x: x.get("created_at", ""),
            reverse=True,
        )
        current_sub = next(
            (s for s in history if s.get("subscription_status") in ("Active", "Expiring Soon")),
            history[0] if history else None,
        )
        return jsonify({
            "plans": plans,
            "current_subscription": current_sub,
            "history": history,
            "razorpay_configured": bool(
                (os.getenv("RAZORPAY_KEY_ID") or "").strip()
                and (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
            ),
        })

    @app.post("/api/chef/subscriptions/checkout")
    @require_roles("chef", "admin")
    def checkout_chef_subscription() -> Any:
        user = session["user"]
        payload = request.get_json(silent=True) or {}
        package_id = str(payload.get("package_id") or "").strip().lower()
        plan = dbm.collection("subscription_plans").find_one({"package_id": package_id})
        if not plan:
            return jsonify({"error": "Invalid subscription package selected."}), 404
        price = plan.get("price")
        if price is None or float(price) <= 0:
            return jsonify({
                "error": f"{plan['package_name']} price has not been configured by the Administrator yet.",
                "price_not_configured": True,
            }), 400

        amount = int(round(float(price)))
        sub_id = f"CSUB-{uuid.uuid4().hex[:8].upper()}"
        now_iso = _utc_now_iso()
        rzp_key = (os.getenv("RAZORPAY_KEY_ID") or "").strip()
        rzp_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()

        gateway_order_id = ""
        gateway_configured = bool(rzp_key and rzp_secret)
        if gateway_configured:
            try:
                auth_b64 = base64.b64encode(f"{rzp_key}:{rzp_secret}".encode("utf-8")).decode("ascii")
                raw = _http_json_post(
                    "https://api.razorpay.com/v1/orders",
                    {
                        "amount": amount * 100,
                        "currency": "INR",
                        "receipt": sub_id,
                        "notes": {"chef_id": user["email"], "package_id": package_id},
                    },
                    {"Authorization": f"Basic {auth_b64}"},
                    timeout=20,
                )
                gateway_order_id = str(json.loads(raw.decode("utf-8")).get("id") or "")
            except Exception as exc:
                return jsonify({"error": f"Payment gateway order creation failed: {exc}"}), 502

        sub_doc = {
            "subscription_id": sub_id,
            "chef_id": user["email"],
            "chef_email": user["email"],
            "chef_name": user.get("name", ""),
            "kitchen_name": user.get("kitchen_name") or user.get("name", ""),
            "package_id": package_id,
            "package_name": plan["package_name"],
            "duration_days": int(plan["duration_days"]),
            "amount": amount,
            "start_date": None,
            "expiry_date": None,
            "payment_status": "Pending Payment",
            "subscription_status": "Pending Payment",
            "transaction_reference": "",
            "gateway": "razorpay" if gateway_configured else "manual_verification",
            "gateway_order_id": gateway_order_id,
            "expiry_notified": False,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        dbm.collection("chef_subscriptions").insert_one(sub_doc)
        return jsonify({
            "ok": True,
            "subscription": _enrich_chef_subscription(sub_doc),
            "gateway_configured": gateway_configured,
            "razorpay_key_id": rzp_key if gateway_configured else "",
            "gateway_order_id": gateway_order_id,
            "message": (
                "Proceed to complete Razorpay payment to activate subscription."
                if gateway_configured
                else "Subscription created in Pending Payment state. Submit your payment UTR/reference below for Admin verification before activation."
            ),
        }), 201

    @app.post("/api/chef/subscriptions/confirm-payment")
    @require_roles("chef", "admin")
    def confirm_chef_subscription_payment() -> Any:
        user = session["user"]
        payload = request.get_json(silent=True) or {}
        sub_id = str(payload.get("subscription_id") or "").strip()
        sub = dbm.collection("chef_subscriptions").find_one({"subscription_id": sub_id})
        if not sub:
            return jsonify({"error": "Subscription record not found."}), 404
        if user["role"] != "admin" and sub.get("chef_email") != user["email"]:
            return jsonify({"error": "Forbidden"}), 403
        if sub.get("payment_status") == "Paid":
            return jsonify({"ok": True, "subscription": _enrich_chef_subscription(sub, dbm)})

        rzp_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
        rzp_order_id = str(payload.get("razorpay_order_id") or "").strip()
        rzp_payment_id = str(payload.get("razorpay_payment_id") or "").strip()
        rzp_signature = str(payload.get("razorpay_signature") or "").strip()
        tx_ref = str(payload.get("transaction_reference") or rzp_payment_id or "").strip()

        if rzp_secret and rzp_order_id and rzp_payment_id and rzp_signature:
            expected_sig = hmac.new(
                rzp_secret.encode("utf-8"),
                f"{rzp_order_id}|{rzp_payment_id}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(expected_sig, rzp_signature):
                return jsonify({"error": "Payment signature verification failed. Subscription remains Pending Payment."}), 400
            if sub.get("gateway_order_id") and sub["gateway_order_id"] != rzp_order_id:
                return jsonify({"error": "Order ID mismatch during payment verification."}), 400

            now_dt = datetime.now(timezone.utc)
            expiry_dt = now_dt + timedelta(days=int(sub.get("duration_days") or 7))
            updates = {
                "payment_status": "Paid",
                "subscription_status": "Active",
                "start_date": now_dt.isoformat(),
                "expiry_date": expiry_dt.isoformat(),
                "transaction_reference": rzp_payment_id,
                "verified_by": "razorpay_hmac",
                "updated_at": now_dt.isoformat(),
            }
            dbm.collection("chef_subscriptions").update_one({"subscription_id": sub_id}, {"$set": updates})
            dbm.collection("payments").insert_one({
                "payment_id": rzp_payment_id,
                "subscription_id": sub_id,
                "chef_email": sub["chef_email"],
                "amount": int(sub.get("amount") or 0),
                "type": "chef_subscription",
                "status": "Paid",
                "created_at": now_dt.isoformat(),
            })
            updated = dbm.collection("chef_subscriptions").find_one({"subscription_id": sub_id})
            return jsonify({"ok": True, "subscription": _enrich_chef_subscription(updated, dbm)})

        if not tx_ref or len(tx_ref) < 6:
            return jsonify({
                "error": "A valid payment transaction reference (min 6 characters) or verified Razorpay signature is required."
            }), 400

        # Without a configured gateway signature, NEVER auto-mark Paid or Active; hold for Admin confirmation
        dbm.collection("chef_subscriptions").update_one(
            {"subscription_id": sub_id},
            {"$set": {
                "transaction_reference": tx_ref,
                "payment_status": "Pending Payment",
                "subscription_status": "Pending Payment",
                "payment_verification_note": "Reference submitted by chef; awaiting Admin payment verification.",
                "updated_at": _utc_now_iso(),
            }},
        )
        dbm.collection("notifications").insert_one({
            "role": "admin",
            "recipient_email": "admin@emeraldheights.in",
            "title": "Chef Subscription Payment Verification Needed",
            "message": f"{sub.get('kitchen_name')} submitted ref {tx_ref} for {sub.get('package_name')} (₹{sub.get('amount')}).",
            "read": False,
            "created_at": _utc_now_iso(),
        })
        updated = dbm.collection("chef_subscriptions").find_one({"subscription_id": sub_id})
        return jsonify({
            "ok": True,
            "pending_verification": True,
            "subscription": _enrich_chef_subscription(updated, dbm),
            "message": "Transaction reference recorded. Subscription will activate after Admin confirms payment.",
        }), 202

    @app.get("/api/admin/subscriptions")
    @require_roles("admin")
    def get_admin_subscriptions() -> Any:
        plan_filter = (request.args.get("plan") or "").strip().lower()
        status_filter = (request.args.get("status") or "").strip().lower()
        plans = _clean_docs(dbm.collection("subscription_plans").find({}).sort("duration_days", 1))
        all_subs = [
            _enrich_chef_subscription(s, dbm)
            for s in dbm.collection("chef_subscriptions").find({})
        ]
        all_subs.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        filtered = all_subs
        if plan_filter and plan_filter != "all":
            filtered = [s for s in filtered if str(s.get("package_id", "")).lower() == plan_filter]
        if status_filter and status_filter != "all":
            filtered = [s for s in filtered if str(s.get("subscription_status", "")).lower() == status_filter]
        total_revenue = sum(int(s.get("amount") or 0) for s in all_subs if s.get("payment_status") == "Paid")
        return jsonify({
            "plans": plans,
            "subscriptions": filtered,
            "all_count": len(all_subs),
            "total_revenue": total_revenue,
            "insights": _compute_admin_insights(dbm)["subscription_analytics"],
        })

    @app.post("/api/admin/subscriptions/plans")
    @require_roles("admin")
    def update_admin_subscription_plans() -> Any:
        payload = request.get_json(silent=True) or {}
        weekly_price = payload.get("weekly_price")
        monthly_price = payload.get("monthly_price")
        if weekly_price is None and monthly_price is None:
            return jsonify({"error": "Provide weekly_price and/or monthly_price."}), 400

        col = dbm.collection("subscription_plans")
        now_iso = _utc_now_iso()
        updates_map = [("weekly", weekly_price), ("monthly", monthly_price)]
        for pkg_id, val in updates_map:
            if val is not None and str(val).strip() != "":
                num = float(val)
                if num <= 0:
                    return jsonify({"error": f"{pkg_id.title()} plan price must be greater than 0."}), 400
                col.update_one(
                    {"package_id": pkg_id},
                    {"$set": {"price": int(round(num)), "updated_at": now_iso}},
                )
        return jsonify({
            "ok": True,
            "plans": _clean_docs(col.find({}).sort("duration_days", 1)),
        })

    @app.post("/api/admin/subscriptions/<sub_id>/verify-payment")
    @require_roles("admin")
    def admin_verify_chef_subscription(sub_id: str) -> Any:
        payload = request.get_json(silent=True) or {}
        decision = str(payload.get("decision") or "approve").strip().lower()
        sub = dbm.collection("chef_subscriptions").find_one({"subscription_id": sub_id})
        if not sub:
            return jsonify({"error": "Subscription not found."}), 404

        now_dt = datetime.now(timezone.utc)
        if decision == "approve":
            tx_ref = str(payload.get("transaction_reference") or sub.get("transaction_reference") or "").strip()
            if not tx_ref:
                return jsonify({"error": "Cannot verify payment without a transaction reference."}), 400
            expiry_dt = now_dt + timedelta(days=int(sub.get("duration_days") or 7))
            dbm.collection("chef_subscriptions").update_one(
                {"subscription_id": sub_id},
                {"$set": {
                    "payment_status": "Paid",
                    "subscription_status": "Active",
                    "start_date": now_dt.isoformat(),
                    "expiry_date": expiry_dt.isoformat(),
                    "transaction_reference": tx_ref,
                    "verified_by": session["user"]["email"],
                    "updated_at": now_dt.isoformat(),
                }},
            )
            dbm.collection("payments").insert_one({
                "payment_id": tx_ref,
                "subscription_id": sub_id,
                "chef_email": sub["chef_email"],
                "amount": int(sub.get("amount") or 0),
                "type": "chef_subscription",
                "status": "Paid",
                "created_at": now_dt.isoformat(),
            })
            dbm.collection("notifications").insert_one({
                "role": "chef",
                "recipient_email": sub["chef_email"],
                "title": f"{sub['package_name']} Activated",
                "message": f"Your {sub['package_name']} payment ({tx_ref}) is verified and active until {expiry_dt.strftime('%Y-%m-%d')}.",
                "read": False,
                "created_at": now_dt.isoformat(),
            })
        else:
            dbm.collection("chef_subscriptions").update_one(
                {"subscription_id": sub_id},
                {"$set": {
                    "payment_status": "Rejected",
                    "subscription_status": "Expired",
                    "updated_at": now_dt.isoformat(),
                }},
            )

        updated = dbm.collection("chef_subscriptions").find_one({"subscription_id": sub_id})
        return jsonify({"ok": True, "subscription": _enrich_chef_subscription(updated, dbm)})

    @app.patch("/api/admin/chefs/<path:chef_email>/approval")
    @require_roles("admin")
    def admin_toggle_chef_approval(chef_email: str) -> Any:
        payload = request.get_json(silent=True) or {}
        decision = str(payload.get("approval_status") or "approved").strip().lower()
        if decision not in ("approved", "pending", "rejected"):
            return jsonify({"error": "Invalid approval status."}), 400
        chef = dbm.collection("chefs").find_one({"email": chef_email.lower()})
        if not chef:
            return jsonify({"error": "Home chef not found."}), 404
        updates: Dict[str, Any] = {"approval_status": decision, "updated_at": _utc_now_iso()}
        if decision == "approved" and chef.get("availability_status") == "unavailable":
            updates["availability_status"] = "available"
        dbm.collection("chefs").update_one({"email": chef_email.lower()}, {"$set": updates})
        return jsonify({"ok": True, "email": chef_email.lower(), "approval_status": decision})

    @app.get("/api/admin/sales-report")
    @require_roles("admin")
    def download_admin_sales_report() -> Any:
        fmt = (request.args.get("format") or "csv").lower()
        orders = _clean_docs(dbm.collection("orders").find({}))
        if fmt == "json":
            return jsonify({"report_generated_at": _utc_now_iso(), "orders": orders})

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "Order ID",
            "Order Type",
            "Customer Name",
            "Flat",
            "Home Chef",
            "Items",
            "Gross Total (INR)",
            "Platform Commission 10% (INR)",
            "Chef Net Earning (INR)",
            "Payment Status",
            "Delivery Status",
            "Created At",
        ])
        for o in orders:
            tot = int(o.get("total", 0))
            comm = int(o.get("platform_commission", round(tot * 0.10)))
            net = int(o.get("chef_net_earning", max(0, tot - comm)))
            writer.writerow([
                o.get("id", ""),
                o.get("order_type", "regular"),
                o.get("customerName", ""),
                o.get("customerFlat", ""),
                o.get("chefName", ""),
                o.get("itemsSummary", ""),
                tot,
                comm,
                net,
                o.get("paymentStatus", ""),
                o.get("status", ""),
                o.get("created_at", ""),
            ])

        return Response(
            buf.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": 'attachment; filename="emerald_kitchen_sales_report.csv"'},
        )

    @app.post("/api/chef/profile")
    @require_roles("chef", "admin")
    def update_chef_profile() -> Any:
        user = session["user"]
        payload = request.get_json(silent=True) or {}
        target_email = (payload.get("email") or user["email"]).strip().lower()
        updates: Dict[str, Any] = {"updated_at": _utc_now_iso()}
        user_updates: Dict[str, Any] = {}
        for field in ("name", "kitchen_name", "specialty", "bio", "profile_pic"):
            if field in payload and payload[field] is not None:
                val = str(payload[field]).strip()
                if field == "profile_pic" and len(val) > 2_500_000:
                    return jsonify({"error": "Profile image exceeds 2.5 MB limit"}), 400
                updates[field] = val
                if field in ("name", "kitchen_name", "profile_pic"):
                    user_updates[field] = val
        dbm.collection("chefs").update_one({"email": target_email}, {"$set": updates}, upsert=True)
        if user_updates:
            dbm.collection("users").update_one({"email": target_email}, {"$set": user_updates})
        if target_email == user["email"]:
            for k, v in user_updates.items():
                session["user"][k] = v
            session.modified = True
        chef_doc = _clean_doc(dbm.collection("chefs").find_one({"email": target_email}))
        return jsonify({"ok": True, "chef": chef_doc, "user": session["user"]})

    @app.get("/api/chat/messages")
    @require_auth
    def get_chat_messages() -> Any:
        user = session["user"]
        order_id = (request.args.get("orderId") or "").strip()
        channel = (request.args.get("channel") or "").strip().lower()
        customer_email = (request.args.get("customerEmail") or "").strip().lower()
        chef_email = (request.args.get("chefEmail") or "").strip().lower()
        conversation_id = (request.args.get("conversationId") or "").strip()
        filt: Dict[str, Any] = {}
        if conversation_id:
            filt["conversation_id"] = conversation_id
        if order_id:
            filt["order_id"] = order_id
        if channel:
            filt["channel"] = channel
        if customer_email and user["role"] in ("chef", "delivery", "admin"):
            filt["customer_email"] = customer_email
        if chef_email and user["role"] in ("customer", "admin"):
            filt["chef_email"] = chef_email
        msgs = _filter_chat_messages_for_user(dbm, user, filt)
        return jsonify({"messages": msgs})

    @app.get("/api/conversations")
    @require_auth
    def get_user_conversations() -> Any:
        _sync_missing_order_conversations(dbm)
        user = session["user"]
        convs = _filter_conversations_for_user(dbm, user, admin_monitor=False)
        return jsonify({"conversations": convs})

    @app.get("/api/admin/conversations")
    @require_roles("admin")
    def get_admin_conversations_monitor() -> Any:
        _sync_missing_order_conversations(dbm)
        user = session["user"]
        order_id = (request.args.get("orderId") or "").strip()
        channel = (request.args.get("channel") or "").strip().lower()
        filt: Dict[str, Any] = {}
        if order_id:
            filt["order_id"] = order_id
        if channel:
            filt["channel"] = channel
        convs = _filter_conversations_for_user(dbm, user, admin_monitor=True)
        msgs = _filter_chat_messages_for_user(dbm, user, filt, admin_monitor=True)
        return jsonify({"conversations": convs, "messages": msgs})

    @app.post("/api/chat/clear")
    @require_auth
    def clear_chat_history() -> Any:
        """Clear authorized user's view of a conversation without affecting other users or analytics."""
        user = session["user"]
        user_email = (user.get("email") or "").strip().lower()
        payload = request.get_json(silent=True) or {}
        channel = (payload.get("channel") or "").strip().lower()
        order_id = (payload.get("orderId") or "").strip()
        customer_email = (payload.get("customerEmail") or "").strip().lower()
        filt: Dict[str, Any] = {}
        if channel:
            filt["channel"] = channel
        if order_id:
            filt["order_id"] = order_id
        if user["role"] == "customer":
            filt["customer_email"] = user_email
        elif customer_email:
            filt["customer_email"] = customer_email
        msgs = _filter_chat_messages_for_user(dbm, user, filt)
        cleared_cnt = 0
        for m in msgs:
            mid = m.get("_id")
            cleared_list = list({*(m.get("cleared_by") or []), user_email})
            if mid:
                dbm.collection("chat_messages").update_one({"_id": mid}, {"$set": {"cleared_by": cleared_list}})
                cleared_cnt += 1
        return jsonify({"ok": True, "clearedCount": cleared_cnt})

    @app.get("/api/delivery/insights")
    @require_roles("delivery", "admin")
    def get_delivery_insights() -> Any:
        user = session["user"]
        partner_email = "" if user["role"] == "admin" else user["email"]
        insights = _compute_delivery_insights(dbm, partner_email)
        return jsonify(insights)

    @app.post("/api/chef/generate-food-image")
    @require_roles("chef", "admin")
    def generate_chef_food_image() -> Any:
        payload = request.get_json(silent=True) or {}
        name = str(payload.get("name") or "").strip()
        category = str(payload.get("category") or "").strip()
        diet = str(payload.get("diet") or "").strip()
        description = str(payload.get("description") or "").strip()
        if not name:
            return jsonify({"error": "Please enter a food name before generating an image."}), 400

        prompt = _build_food_image_prompt(name, category, diet, description)
        try:
            img_bytes, ext, provider = _generate_food_image_bytes(prompt)
        except RuntimeError as exc:
            if str(exc) == "NO_IMAGE_PROVIDER":
                return jsonify({
                    "error": "AI image generation requires GEMINI_API_KEY, OPENAI_API_KEY, or HF_TOKEN in .env. Add a key and restart the server, or use Manual Image Upload below.",
                    "configuration_required": True,
                    "missing_keys": ["GEMINI_API_KEY", "OPENAI_API_KEY", "HF_TOKEN"],
                    "prompt": prompt,
                }), 503
            logger.warning("AI food image generation failed for %s: %s", name, exc)
            return jsonify({
                "error": f"AI image generation failed: {exc}",
                "prompt": prompt,
            }), 502

        img_url = _save_dish_image_bytes(name, img_bytes, ext)
        return jsonify({
            "ok": True,
            "image_url": img_url,
            "prompt": prompt,
            "provider": provider,
        })

    @app.post("/api/chef/upload-food-image")
    @require_roles("chef", "admin")
    def upload_chef_food_image() -> Any:
        file_obj = request.files.get("image")
        dish_name = str(request.form.get("name") or "dish").strip()
        if not file_obj or not file_obj.filename:
            return jsonify({"error": "Please choose an image file to upload."}), 400
        safe_name = secure_filename(file_obj.filename)
        ext = safe_name.rsplit(".", 1)[-1].lower() if "." in safe_name else ""
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            return jsonify({"error": "Supported image formats: PNG, JPG, JPEG, WEBP."}), 400
        raw_bytes = file_obj.read()
        if not raw_bytes:
            return jsonify({"error": "Uploaded image file is empty."}), 400
        if len(raw_bytes) > 5 * 1024 * 1024:
            return jsonify({"error": "Image file exceeds 5 MB limit."}), 400
        img_url = _save_dish_image_bytes(dish_name, raw_bytes, ext)
        return jsonify({"ok": True, "image_url": img_url})

    @app.get("/api/reports/calendar")
    @require_roles("chef", "delivery", "admin")
    def get_calendar_reports() -> Any:
        user = session["user"]
        month_str = (request.args.get("month") or "").strip() or None
        selected_date = (request.args.get("date") or "").strip() or None
        scope = (request.args.get("scope") or user["role"]).strip().lower()
        if scope == "delivery" or user["role"] == "delivery":
            partner_email = "" if user["role"] == "admin" else user["email"]
            return jsonify(_compute_delivery_calendar_report(dbm, month_str, selected_date, partner_email))
        kitchen_name = "" if (user["role"] == "admin" and scope == "admin") else (user.get("kitchen_name") or "")
        report = _compute_calendar_report(dbm, month_str, selected_date, kitchen_name)
        return jsonify(report)

    return app


app = create_app()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=os.getenv("FLASK_ENV") == "development")
