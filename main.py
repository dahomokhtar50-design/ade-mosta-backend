
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request, Depends
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from datetime import datetime, timedelta
from itsdangerous import URLSafeSerializer, BadSignature
import sqlite3
import os
import uuid
import csv

APP_TITLE = "ADE Mostaganem - Backend"
DB_PATH = "ade.db"

UPLOAD_DIR = "uploads"
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Zone (approx) Mostaganem: ajuste si besoin
MOSTA_LAT_MIN = 35.55
MOSTA_LAT_MAX = 36.15
MOSTA_LON_MIN = -0.85
MOSTA_LON_MAX = 0.55

# Admin (CHANGE en production via variables d'environnement)
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "admin123")
SESSION_SECRET = os.environ.get("SESSION_SECRET", "CHANGE_THIS_SECRET")

serializer = URLSafeSerializer(SESSION_SECRET, salt="ade-admin")

app = FastAPI(title=APP_TITLE)
templates = Jinja2Templates(directory="templates")

app.mount("/static", StaticFiles(directory="static"), name="static")
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = db()
    cur = conn.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS reports (
        id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        category TEXT NOT NULL,
        description TEXT NOT NULL,
        phone TEXT,
        lat REAL NOT NULL,
        lon REAL NOT NULL,
        photo_filename TEXT,
        status TEXT NOT NULL DEFAULT 'RECEIVED',
        admin_note TEXT
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS announcements (
        id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        kind TEXT NOT NULL,         -- COUPURE | INFO | ALERTE
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        sector TEXT,                -- quartier/commune
        starts_at TEXT,
        ends_at TEXT
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS app_config (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        maintenance INTEGER NOT NULL DEFAULT 0,
        maintenance_message TEXT NOT NULL DEFAULT 'Application en maintenance. Merci de réessayer plus tard.'
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS app_usage (
        device_id TEXT PRIMARY KEY,
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        app_version TEXT
    )
    """)

    # Ensure config row exists
    cur.execute("SELECT id FROM app_config WHERE id=1")
    if cur.fetchone() is None:
        cur.execute("INSERT INTO app_config (id, maintenance, maintenance_message) VALUES (1, 0, ?)",
                    ("Application en maintenance. Merci de réessayer plus tard.",))

    conn.commit()
    conn.close()

init_db()

def in_mostaganem(lat: float, lon: float) -> bool:
    return (MOSTA_LAT_MIN <= lat <= MOSTA_LAT_MAX) and (MOSTA_LON_MIN <= lon <= MOSTA_LON_MAX)

def is_admin(request: Request) -> bool:
    token = request.cookies.get("ade_admin")
    if not token:
        return False
    try:
        data = serializer.loads(token)
        return data.get("u") == ADMIN_USER
    except BadSignature:
        return False

def require_admin(request: Request):
    if not is_admin(request):
        raise HTTPException(status_code=401, detail="Admin requis")
    return True

class ReportOut(BaseModel):
    id: str
    created_at: str
    category: str
    description: str
    phone: str | None
    lat: float
    lon: float
    photo_url: str | None
    status: str
    admin_note: str | None = None

class AnnouncementOut(BaseModel):
    id: str
    created_at: str
    kind: str
    title: str
    body: str
    sector: str | None = None
    starts_at: str | None = None
    ends_at: str | None = None

class ConfigOut(BaseModel):
    maintenance: bool
    message: str

class PingIn(BaseModel):
    device_id: str
    app_version: str | None = None

@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse("home.html", {"request": request, "title": APP_TITLE})

@app.get("/api/config", response_model=ConfigOut)
def get_config():
    conn = db()
    cur = conn.cursor()
    cur.execute("SELECT maintenance, maintenance_message FROM app_config WHERE id=1")
    row = cur.fetchone()
    conn.close()
    if not row:
        return ConfigOut(maintenance=False, message="")
    return ConfigOut(maintenance=bool(row["maintenance"]), message=row["maintenance_message"])

@app.post("/api/ping")
def ping(p: PingIn):
    device_id = (p.device_id or "").strip()
    if len(device_id) < 8:
        raise HTTPException(status_code=400, detail="device_id invalide.")
    now = datetime.utcnow().isoformat()

    conn = db()
    cur = conn.cursor()
    cur.execute("SELECT device_id FROM app_usage WHERE device_id=?", (device_id,))
    if cur.fetchone() is None:
        cur.execute("""
          INSERT INTO app_usage (device_id, first_seen, last_seen, app_version)
          VALUES (?, ?, ?, ?)
        """, (device_id, now, now, (p.app_version or None)))
    else:
        cur.execute("""
          UPDATE app_usage SET last_seen=?, app_version=? WHERE device_id=?
        """, (now, (p.app_version or None), device_id))
    conn.commit()
    conn.close()
    return {"ok": True}

@app.post("/api/reports", response_model=ReportOut)
async def create_report(
    category: str = Form(...),
    description: str = Form(...),
    phone: str | None = Form(None),
    lat: float = Form(...),
    lon: float = Form(...),
    photo: UploadFile | None = File(None),
):
    cfg = get_config()
    if cfg.maintenance:
        raise HTTPException(status_code=503, detail=cfg.message)

    category = category.strip().upper()
    if category not in {"FACTURE", "COUPURE", "FUITE", "QUALITE"}:
        raise HTTPException(status_code=400, detail="Catégorie invalide.")
    if not in_mostaganem(lat, lon):
        raise HTTPException(status_code=400, detail="Signalement hors zone Mostaganem.")

    photo_filename = None
    if photo is not None:
        ext = os.path.splitext(photo.filename or "")[1].lower()
        if ext not in {".jpg", ".jpeg", ".png", ".webp", ""}:
            raise HTTPException(status_code=400, detail="Format photo non supporté.")
        photo_filename = f"{uuid.uuid4().hex}{ext or '.jpg'}"
        photo_path = os.path.join(UPLOAD_DIR, photo_filename)
        content = await photo.read()
        with open(photo_path, "wb") as f:
            f.write(content)

    rid = uuid.uuid4().hex
    created_at = datetime.utcnow().isoformat()

    conn = db()
    cur = conn.cursor()
    cur.execute("""
      INSERT INTO reports (id, created_at, category, description, phone, lat, lon, photo_filename, status, admin_note)
      VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'RECEIVED', NULL)
    """, (rid, created_at, category, description.strip(), (phone or None), lat, lon, photo_filename))
    conn.commit()
    conn.close()

    photo_url = f"/uploads/{photo_filename}" if photo_filename else None
    return ReportOut(
        id=rid, created_at=created_at, category=category, description=description.strip(),
        phone=(phone or None), lat=lat, lon=lon, photo_url=photo_url, status="RECEIVED", admin_note=None
    )

@app.get("/api/reports/{report_id}", response_model=ReportOut)
def get_report(report_id: str):
    conn = db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM reports WHERE id=?", (report_id,))
    row = cur.fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Signalement introuvable.")

    photo_url = f"/uploads/{row['photo_filename']}" if row["photo_filename"] else None
    return ReportOut(
        id=row["id"], created_at=row["created_at"], category=row["category"],
        description=row["description"], phone=row["phone"], lat=row["lat"], lon=row["lon"],
        photo_url=photo_url, status=row["status"], admin_note=row["admin_note"]
    )

@app.get("/api/announcements", response_model=list[AnnouncementOut])
def list_announcements(limit: int = 30):
    conn = db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM announcements ORDER BY created_at DESC LIMIT ?", (limit,))
    rows = cur.fetchall()
    conn.close()
    return [AnnouncementOut(**dict(r)) for r in rows]

# ---------------- ADMIN WEB ----------------

@app.get("/admin/login", response_class=HTMLResponse)
def admin_login_page(request: Request):
    return templates.TemplateResponse("login.html", {"request": request, "title": "Connexion admin"})

@app.post("/admin/login")
def admin_login(request: Request, username: str = Form(...), password: str = Form(...)):
    if username != ADMIN_USER or password != ADMIN_PASS:
        return templates.TemplateResponse("login.html", {
            "request": request, "title": "Connexion admin", "error": "Identifiants invalides."
        })
    token = serializer.dumps({"u": username, "ts": datetime.utcnow().isoformat()})
    resp = RedirectResponse(url="/admin", status_code=303)
    resp.set_cookie("ade_admin", token, httponly=True, samesite="lax")
    return resp

@app.get("/admin/logout")
def admin_logout():
    resp = RedirectResponse(url="/", status_code=303)
    resp.delete_cookie("ade_admin")
    return resp

def usage_stats():
    conn = db()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) n FROM app_usage")
    total = cur.fetchone()["n"]
    now = datetime.utcnow()
    active_24h = (now - timedelta(hours=24)).isoformat()
    active_7d = (now - timedelta(days=7)).isoformat()
    cur.execute("SELECT COUNT(*) n FROM app_usage WHERE last_seen >= ?", (active_24h,))
    a24 = cur.fetchone()["n"]
    cur.execute("SELECT COUNT(*) n FROM app_usage WHERE last_seen >= ?", (active_7d,))
    a7 = cur.fetchone()["n"]
    cur.execute("SELECT last_seen FROM app_usage ORDER BY last_seen DESC LIMIT 1")
    r = cur.fetchone()
    last_seen = r["last_seen"] if r else None
    conn.close()
    return {"total_devices": total, "active_24h": a24, "active_7d": a7, "last_seen": last_seen}

@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard(
    request: Request,
    category: str | None = None,
    status: str | None = None,
    q: str | None = None,
    _: bool = Depends(require_admin),
):
    conn = db()
    cur = conn.cursor()

    cur.execute("SELECT maintenance, maintenance_message FROM app_config WHERE id=1")
    cfg = cur.fetchone()
    config = {"maintenance": bool(cfg["maintenance"]), "message": cfg["maintenance_message"]} if cfg else {"maintenance": False, "message": ""}

    where = []
    params = []
    if category and category.upper() in {"FACTURE","COUPURE","FUITE","QUALITE"}:
        where.append("category = ?"); params.append(category.upper())
    if status and status.upper() in {"RECEIVED","IN_PROGRESS","ASSIGNED","RESOLVED","REJECTED"}:
        where.append("status = ?"); params.append(status.upper())
    if q and q.strip():
        where.append("(id LIKE ? OR description LIKE ? OR phone LIKE ?)")
        s = f"%{q.strip()}%"; params.extend([s,s,s])
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    cur.execute(f"SELECT * FROM reports {where_sql} ORDER BY created_at DESC LIMIT 200", params)
    reports = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT category, COUNT(*) n FROM reports GROUP BY category")
    by_category = {r["category"]: r["n"] for r in cur.fetchall()}
    cur.execute("SELECT status, COUNT(*) n FROM reports GROUP BY status")
    by_status = {r["status"]: r["n"] for r in cur.fetchall()}

    cur.execute("SELECT * FROM announcements ORDER BY created_at DESC LIMIT 50")
    announcements = [dict(a) for a in cur.fetchall()]

    conn.close()

    return templates.TemplateResponse("admin.html", {
        "request": request,
        "title": "Dashboard ADE Mostaganem",
        "reports": reports,
        "by_category": by_category,
        "by_status": by_status,
        "announcements": announcements,
        "filters": {"category": category or "", "status": status or "", "q": q or ""},
        "bbox": {"lat_min": MOSTA_LAT_MIN, "lat_max": MOSTA_LAT_MAX, "lon_min": MOSTA_LON_MIN, "lon_max": MOSTA_LON_MAX},
        "config": config,
        "usage": usage_stats(),
    })

@app.post("/admin/config/update")
def admin_update_config(
    request: Request,
    maintenance: str | None = Form(None),
    maintenance_message: str | None = Form(None),
    _: bool = Depends(require_admin),
):
    m = 1 if maintenance == "on" else 0
    msg = (maintenance_message or "").strip() or "Application en maintenance. Merci de réessayer plus tard."
    conn = db()
    cur = conn.cursor()
    cur.execute("UPDATE app_config SET maintenance=?, maintenance_message=? WHERE id=1", (m, msg))
    conn.commit()
    conn.close()
    return RedirectResponse(url="/admin", status_code=303)

@app.post("/admin/reports/{report_id}/update")
def admin_update_report(
    request: Request,
    report_id: str,
    new_status: str = Form(...),
    admin_note: str | None = Form(None),
    _: bool = Depends(require_admin),
):
    new_status = new_status.strip().upper()
    if new_status not in {"RECEIVED","IN_PROGRESS","ASSIGNED","RESOLVED","REJECTED"}:
        raise HTTPException(status_code=400, detail="Statut invalide.")
    conn = db()
    cur = conn.cursor()
    cur.execute("UPDATE reports SET status=?, admin_note=? WHERE id=?", (new_status, (admin_note or None), report_id))
    if cur.rowcount == 0:
        conn.close()
        raise HTTPException(status_code=404, detail="Signalement introuvable.")
    conn.commit()
    conn.close()
    return RedirectResponse(url="/admin", status_code=303)

@app.get("/admin/export.csv")
def admin_export_csv(_: bool = Depends(require_admin)):
    conn = db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM reports ORDER BY created_at DESC")
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()

    path = "export_reports.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=[
            "id","created_at","category","description","phone","lat","lon","photo_filename","status","admin_note"
        ])
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return FileResponse(path, media_type="text/csv", filename="reports.csv")

@app.post("/admin/announcements/create")
def admin_create_announcement(
    request: Request,
    kind: str = Form(...),
    title: str = Form(...),
    body: str = Form(...),
    sector: str | None = Form(None),
    starts_at: str | None = Form(None),
    ends_at: str | None = Form(None),
    _: bool = Depends(require_admin),
):
    kind = kind.strip().upper()
    if kind not in {"COUPURE","INFO","ALERTE"}:
        raise HTTPException(status_code=400, detail="Type invalide.")
    aid = uuid.uuid4().hex
    created_at = datetime.utcnow().isoformat()
    conn = db()
    cur = conn.cursor()
    cur.execute("""
      INSERT INTO announcements (id, created_at, kind, title, body, sector, starts_at, ends_at)
      VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (aid, created_at, kind, title.strip(), body.strip(),
          (sector or "").strip() or None, (starts_at or "").strip() or None, (ends_at or "").strip() or None))
    conn.commit()
    conn.close()
    return RedirectResponse(url="/admin", status_code=303)

@app.get("/health", response_class=PlainTextResponse)
def health():
    return "OK"
