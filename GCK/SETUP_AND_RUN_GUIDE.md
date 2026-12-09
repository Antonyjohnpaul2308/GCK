# Gated Community Kitchen — Complete Setup, MongoDB & Run Guide

This guide covers everything needed to configure **Python**, **MongoDB (Local or MongoDB Atlas)**, **environment variables**, **run commands**, **API verification**, and **automated tests** for the **Gated Community Kitchen (Emerald Heights)** platform.

---

## 1. Prerequisites

- **Python** `3.10+` (verified on Python `3.13.12`)
- **Database** (choose one):
  - **MongoDB Atlas** (Free Cloud M0 Cluster — recommended for cloud hosting)
  - **MongoDB Community Server** (Local installation on port `27017`)
  - *Note:* If no MongoDB instance is reachable, `db.py` automatically falls back to `local_fallback_db.json` so the app can still run for quick previews.
- **Groq API Key** *(optional)* — enables `llama-3.3-70b-versatile` natural-language craving search; without it, the app uses a built-in deterministic parser.

---

## 2. Project Structure

```text
GCK/
├── app.py                  # Flask server, auth (sign-in & sign-up), role isolation, REST APIs
├── db.py                   # PyMongo + Certifi MongoDB manager (15 collections) & local fallback
├── index.html              # Complete Dark Obsidian & Amber Gold frontend UI
├── static/
│   └── backend_sync.js     # Frontend-to-Flask synchronization bridge
├── test_app.py             # Automated unittest suite (11 tests)
├── requirements.txt        # Pinned Python dependencies
├── .env.example            # Environment variable template
└── SETUP_AND_RUN_GUIDE.md  # This guide
```

---

## 3. Step 1 — Create Virtual Environment & Install Dependencies

### Windows (PowerShell)

```powershell
cd C:\Users\ELCOT\Documents\GCK

# 1. Create virtual environment (if not already created)
python -m venv .venv

# 2. Install all dependencies from requirements.txt
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### Linux / macOS (Bash)

```bash
cd /path/to/GCK

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

---

## 4. Step 2 — MongoDB Setup (Choose Local or Atlas)

The backend (`db.py`) connects to MongoDB using `MONGO_URI` and `MONGO_DB_NAME` from `.env`, automatically creates indexes (`users.email`, `food_items.id`, `orders.id`, `promotions.code`), and seeds all **15 collections** on first startup:

`users`, `customers`, `chefs`, `delivery_partners`, `food_items`, `food_inventory`, `orders`, `cart`, `payments`, `reviews`, `notifications`, `food_waste_records`, `promotions`, `marketing_campaigns`, `marketing_analytics`.

### Option A: MongoDB Atlas (Cloud)

1. Sign in to [MongoDB Atlas](https://cloud.mongodb.com) and create a free **M0** cluster.
2. Go to **Database Access** → **Add New Database User** (create a username & password with `Read and write to any database`).
3. Go to **Network Access** → **Add IP Address** → allow your current IP (or `0.0.0.0/0` for development/cloud deployment).
4. Go to **Database** → **Connect** → **Drivers (Python)** and copy your connection string:
   ```text
   mongodb+srv://<username>:<password>@cluster0.xxxxx.mongodb.net/gated_community_kitchen?retryWrites=true&w=majority
   ```
5. Paste this into `MONGO_URI` in your `.env` file (`db.py` automatically applies `certifi.where()` TLS verification for `mongodb+srv://` URIs).

---

### Option B: Local MongoDB Community Server

#### Windows (PowerShell)

1. Install **MongoDB Community Server** (and optionally **MongoDB Compass** / **mongosh**) from the official MongoDB Download Center.
2. Start or verify the Windows MongoDB service:
   ```powershell
   # Check MongoDB service status
   Get-Service MongoDB

   # Start MongoDB service (run PowerShell as Administrator if stopped)
   Start-Service MongoDB
   ```
   Or run `mongod` manually if installed without a Windows service:
   ```powershell
   mkdir C:\data\db -Force
   mongod --dbpath C:\data\db
   ```
3. Verify MongoDB is listening on `localhost:27017`:
   ```powershell
   mongosh "mongodb://localhost:27017/" --eval "db.adminCommand('ping')"
   ```

#### macOS (Homebrew)

```bash
brew tap mongodb/brew
brew install mongodb-community
brew services start mongodb-community
mongosh --eval "db.adminCommand('ping')"
```

#### Ubuntu / Debian Linux

```bash
sudo systemctl start mongod
sudo systemctl enable mongod
sudo systemctl status mongod
mongosh --eval "db.adminCommand('ping')"
```

---

## 5. Step 3 — Configure `.env`

Copy `.env.example` to `.env`:

### Windows (PowerShell)

```powershell
Copy-Item .env.example .env
```

### Linux / macOS (Bash)

```bash
cp .env.example .env
```

Edit `.env` with your settings:

```ini
# Flask Session & App Configuration
FLASK_SECRET_KEY=replace-with-a-long-random-secret-key
FLASK_ENV=development
PORT=5000

# MongoDB / MongoDB Atlas Configuration
# For Local MongoDB:
MONGO_URI=mongodb://localhost:27017/
# Or for MongoDB Atlas:
# MONGO_URI=mongodb+srv://<user>:<password>@cluster0.xxxxx.mongodb.net/gated_community_kitchen?retryWrites=true&w=majority
MONGO_DB_NAME=gated_community_kitchen

# Groq AI API Key (Optional - enables llama-3.3-70b-versatile natural language craving search)
GROQ_API_KEY=
```

> **Important:** Make sure `GCK_FORCE_LOCAL_DB` is **not** set in your environment when connecting to a real MongoDB instance.

---

## 6. Step 4 — Run the Application

### Development Server (Windows PowerShell)

```powershell
.venv\Scripts\python.exe app.py
```

### Development Server (Linux / macOS)

```bash
.venv/bin/python app.py
```

Open in your browser:

```text
http://127.0.0.1:5000
```

### Production WSGI Server (Linux / Render / Railway)

```bash
gunicorn app:app --bind 0.0.0.0:5000 --workers 2
```

*(Note: `gunicorn` is a UNIX WSGI server; on Windows use `python app.py` or a Windows-compatible WSGI server such as Waitress.)*

---

## 7. Step 5 — Verify MongoDB Connection & Collections

1. **Check the Health API** (while the server is running):
   ```powershell
   Invoke-RestMethod http://127.0.0.1:5000/api/health
   ```
   Or with `curl`:
   ```bash
   curl http://127.0.0.1:5000/api/health
   ```
   - If connected to MongoDB/Atlas, `"database_mode"` will return `"mongodb"`.
   - If MongoDB is unreachable, `"database_mode"` will return `"local_fallback"`.

2. **Inspect Seeded Collections in `mongosh`**:
   ```javascript
   use gated_community_kitchen
   show collections
   db.users.find({}, { email: 1, role: 1, flat_no: 1, _id: 0 })
   db.food_items.countDocuments()
   db.orders.find().pretty()
   ```

---

## 8. Step 6 — Run Automated Tests

Run the full `unittest` suite (`11` tests covering UI serving, all 15 collections, sign-up/sign-in, flat verification, role isolation, orders, inventory, wallet, subscriptions, chef publishing, delivery stage tracking, and search parsing):

### Windows (PowerShell)

```powershell
.venv\Scripts\python.exe -m unittest test_app.py -v
```

### Linux / macOS

```bash
.venv/bin/python -m unittest test_app.py -v
```

---

## 9. Accounts & Sign-Up Reference

### Registering New Users (Sign Up)
On the login portal, click **Sign Up / Register**, select a role tab (**Customer**, **Home Chef**, or **Delivery Partner**), fill in Name, Email, Block (`Block A`–`Block D`), Flat No., and Password (min 6 characters), and submit. The account is saved directly to `users` and its role collection (`customers`, `chefs`, or `delivery_partners`) in MongoDB.

### Pre-Seeded Demo Accounts (Sign In)

| Role | Email | Flat / Unit | Password |
| :--- | :--- | :--- | :--- |
| **Customer** | `ananya@emeraldheights.in` | `B-402` | `customer123` |
| **Customer** | `rohan@emeraldheights.in` | `C-109` | `customer123` |
| **Home Chef** | `priya.chef@emeraldheights.in` | `A-204` | `chef123` |
| **Home Chef** | `zoya.chef@emeraldheights.in` | `B-305` | `chef123` |
| **Delivery Partner** | `arun.delivery@emeraldheights.in` | `Ground Floor` | `delivery123` |
| **Administrator** | `admin@emeraldheights.in` | `Admin-01` | `Admin@123` |

---

## 10. Troubleshooting

| Issue | Fix |
| :--- | :--- |
| `/api/health` shows `"database_mode": "local_fallback"` instead of `"mongodb"` | Verify `MONGO_URI` in `.env`, ensure local `MongoDB` service is running on port `27017` (or your Atlas IP allowlist includes your current IP), then restart `app.py`. |
| MongoDB Atlas SSL/TLS handshake error | Keep `certifi==2024.8.30` installed and ensure your Atlas URI starts with `mongodb+srv://`. |
| Port `5000` already in use | Set `PORT=5050` in `.env` and restart `app.py`, then open `http://127.0.0.1:5050`. |
| Reset seeded local fallback data | Stop the server, delete `local_fallback_db.json`, and restart `app.py`. |
