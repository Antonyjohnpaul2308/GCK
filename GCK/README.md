# Gated Community Kitchen (Emerald Heights)

Full-stack, role-isolated resident food & tiffin platform built with **Flask**, **MongoDB / MongoDB Atlas**, **Werkzeug**, **Groq**, **Bootstrap 5**, and **Chart.js**.

## Project Files

- `index.html` — Exact Dark Obsidian & Amber Gold frontend UI across Customer, Home Chef, Delivery Partner, Administrator, and About Us modules.
- `static/backend_sync.js` — Client-side bridge connecting the UI to Flask REST endpoints (`/api/bootstrap`, `/api/sync`, `/api/auth/login`, `/api/auth/logout`, `/api/search/parse`).
- `app.py` — Flask application server, session-based role isolation, REST APIs, and Groq natural-language search integration.
- `db.py` — PyMongo + Certifi MongoDB Atlas manager across all 15 collections (`users`, `customers`, `chefs`, `delivery_partners`, `food_items`, `food_inventory`, `orders`, `cart`, `payments`, `reviews`, `notifications`, `food_waste_records`, `promotions`, `marketing_campaigns`, `marketing_analytics`) with automatic local fallback when MongoDB is unavailable.
- `test_app.py` — Automated `unittest` suite.
- `requirements.txt` — Python dependencies.
- `.env.example` — Environment variable template (`FLASK_SECRET_KEY`, `MONGO_URI`, `MONGO_DB_NAME`, `GROQ_API_KEY`).

## Demo Resident Accounts

| Role | Email | Flat / Unit | Password |
| :--- | :--- | :--- | :--- |
| Customer | `ananya@emeraldheights.in` | `B-402` | `customer123` |
| Home Chef | `priya.chef@emeraldheights.in` | `A-204` | `chef123` |
| Delivery Partner | `arun.delivery@emeraldheights.in` | `Ground Floor` | `delivery123` |
| Administrator | `admin@emeraldheights.in` | `Admin-01` | `Admin@123` |

## Setup & Run

```bash
pip install -r requirements.txt
cp .env.example .env
python app.py
```

Production WSGI:

```bash
gunicorn app:app
```

Run automated tests:

```bash
python -m unittest test_app.py -v
```
