"""Web app: upload many photos of "PHIẾU XIN VISA", OCR them in the background, store records, filter duplicates.

Run:  python app.py   (then open http://localhost:8000)
"""
import base64
import csv
import hashlib
import secrets
import io
import json
import os
import re
import sqlite3
import threading
import time
import traceback
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import export_xlsx as export_xlsx_mod
import ocr

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
UPLOAD_DIR = os.path.join(DATA, "uploads")
CROP_DIR = os.path.join(DATA, "crops")
DB_PATH = os.path.join(DATA, "visa.db")
for d in (UPLOAD_DIR, CROP_DIR):
    os.makedirs(d, exist_ok=True)

IMAGE_WORKERS = int(os.environ.get("OCR_IMAGE_WORKERS", "3"))  # photos processed at the same time
MODELS = [m.strip() for m in os.environ.get(
    "OCR_MODELS", "cc/claude-opus-5-5,cc/claude-sonnet-5-5,cc/claude-haiku-5-5,cc/claude-haiku-4-5-20251001"
).split(",") if m.strip()]
if ocr.MODEL not in MODELS:
    MODELS.insert(0, ocr.MODEL)

# ---------------------------------------------------------------- database

_lock = threading.RLock()
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.executescript("""
CREATE TABLE IF NOT EXISTS uploads (
  id TEXT PRIMARY KEY,
  sha256 TEXT,
  filename TEXT,
  path TEXT,
  model TEXT,
  status TEXT,            -- queued | processing | done | error | duplicate
  error TEXT,
  n_cards INTEGER DEFAULT 0,
  usage TEXT,
  duplicate_of TEXT,
  created_at TEXT,
  finished_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_uploads_sha ON uploads(sha256);
CREATE TABLE IF NOT EXISTS records (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  upload_id TEXT,
  ten TEXT, lop TEXT, truong TEXT, sdt TEXT, quan_tam TEXT,
  ghi_chu TEXT,
  confidence TEXT,
  warnings TEXT,
  crop TEXT,
  status TEXT DEFAULT 'new',   -- new | verified | duplicate
  duplicate_of INTEGER,
  dup_reason TEXT,
  edited INTEGER DEFAULT 0,
  created_at TEXT,
  updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_records_sdt ON records(sdt);
""")
db.commit()


def now():
    return datetime.now().isoformat(timespec="seconds")


def q(sql, args=(), one=False):
    with _lock:
        cur = db.execute(sql, args)
        rows = cur.fetchall()
        db.commit()
    rows = [dict(r) for r in rows]
    return (rows[0] if rows else None) if one else rows


def execute(sql, args=()):
    with _lock:
        cur = db.execute(sql, args)
        db.commit()
        return cur.lastrowid


# ---------------------------------------------------------------- duplicate detection

def fold(s: str | None) -> str:
    """lowercase, strip Vietnamese accents and non-alphanumerics: 'Trần Quỳnh Thư' -> 'tranquynhthu'"""
    if not s:
        return ""
    s = s.replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return re.sub(r"[^a-z0-9]", "", s.lower())


def school_key(s):
    return fold(re.sub(r"^\s*THPT\s*", "", s or "", flags=re.I))


def find_duplicate(rec: dict, exclude_id: int | None = None):
    """Returns (record_id, reason) of an earlier record this one duplicates, or (None, None).
    Rules: same valid phone number  OR  same name (accent-insensitive) + same class or same school."""
    others = q("SELECT id, ten, lop, truong, sdt FROM records WHERE status != 'duplicate' AND id != ? ORDER BY id",
               (exclude_id or -1,))
    name = fold(rec.get("ten"))
    phone = rec.get("sdt") or ""
    for o in others:
        if phone and len(phone) >= 9 and phone == (o["sdt"] or ""):
            return o["id"], f"Trùng SĐT với #{o['id']}"
    if name:
        for o in others:
            if name == fold(o["ten"]):
                same_class = rec.get("lop") and rec.get("lop") == o["lop"]
                same_school = school_key(rec.get("truong")) and school_key(rec.get("truong")) == school_key(o["truong"])
                if same_class or same_school:
                    return o["id"], f"Trùng tên + {'lớp' if same_class else 'trường'} với #{o['id']}"
    return None, None


def recheck_dependents(record_id: int):
    """A record that pointed at this one as its original gets re-evaluated (e.g. after the original is deleted)."""
    for r in q("SELECT * FROM records WHERE duplicate_of = ?", (record_id,)):
        dup, reason = find_duplicate(r, exclude_id=r["id"])
        execute("UPDATE records SET status=?, duplicate_of=?, dup_reason=?, updated_at=? WHERE id=?",
                ("duplicate" if dup else "new", dup, reason, now(), r["id"]))


# ---------------------------------------------------------------- background worker

_pool = ThreadPoolExecutor(max_workers=IMAGE_WORKERS)
_save_lock = threading.Lock()  # serialise "check duplicate + insert" so two photos of the same card can't race


def upload_path(up) -> str:
    """Stored paths may be absolute from another machine/folder: always resolve inside UPLOAD_DIR."""
    return os.path.join(UPLOAD_DIR, os.path.basename(up["path"])) if up and up["path"] else ""


def process_upload(upload_id: str):
    up = q("SELECT * FROM uploads WHERE id=?", (upload_id,), one=True)
    if not up or up["status"] not in ("queued",):
        return
    execute("UPDATE uploads SET status='processing', error=NULL WHERE id=?", (upload_id,))
    try:
        with open(upload_path(up), "rb") as f:
            result = ocr.process_image(f.read(), model=up["model"])
        with _save_lock:
            if not q("SELECT 1 FROM uploads WHERE id=?", (upload_id,), one=True):
                return  # photo was deleted while it was being read
            for i, card in enumerate(result["cards"]):
                crop_name = f"{upload_id}_{i}.jpg"
                with open(os.path.join(CROP_DIR, crop_name), "wb") as f:
                    f.write(card["crop"])
                dup, reason = find_duplicate(card)
                execute(
                    """INSERT INTO records (upload_id, ten, lop, truong, sdt, quan_tam, ghi_chu, confidence, warnings,
                       crop, status, duplicate_of, dup_reason, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (upload_id, card["ten"], card["lop"], card["truong"], card["sdt"], card["quan_tam"],
                     card["ghi_chu"], json.dumps(card["confidence"]), json.dumps(card["warnings"], ensure_ascii=False),
                     crop_name, "duplicate" if dup else "new", dup, reason, now(), now()))
        execute("UPDATE uploads SET status='done', n_cards=?, usage=?, finished_at=? WHERE id=?",
                (len(result["cards"]), json.dumps(result["usage"]), now(), upload_id))
    except Exception as e:  # keep the worker alive; the upload can be retried from the UI
        traceback.print_exc()
        execute("UPDATE uploads SET status='error', error=?, finished_at=? WHERE id=?",
                (f"{type(e).__name__}: {e}"[:500], now(), upload_id))


def enqueue(upload_id: str):
    _pool.submit(process_upload, upload_id)


# resume work interrupted by a restart
execute("UPDATE uploads SET status='queued' WHERE status='processing'")
for row in q("SELECT id FROM uploads WHERE status='queued' ORDER BY created_at"):
    enqueue(row["id"])

# ---------------------------------------------------------------- API

app = FastAPI(title="Visa OCR")

# HTTP Basic auth for the whole site when APP_PASSWORD is set (the data is students' names + phone numbers).
APP_USER = os.environ.get("APP_USER", "admin")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    if not APP_PASSWORD or request.url.path == "/api/health":
        return await call_next(request)
    header = request.headers.get("authorization", "")
    if header.lower().startswith("basic "):
        try:
            user, _, pwd = base64.b64decode(header[6:]).decode("utf-8").partition(":")
        except (ValueError, UnicodeDecodeError):
            user, pwd = "", ""
        if secrets.compare_digest(user.encode(), APP_USER.encode()) and \
                secrets.compare_digest(pwd.encode(), APP_PASSWORD.encode()):
            return await call_next(request)
    return Response("Cần đăng nhập", status_code=401, headers={"WWW-Authenticate": 'Basic realm="visa-ocr", charset="UTF-8"'})


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/config")
def config():
    return {"models": MODELS, "default_model": ocr.MODEL}


@app.post("/api/upload")
async def upload(files: list[UploadFile] = File(...), hashes: str = Form("[]"), model: str = Form("")):
    """hashes: JSON list of client-side SHA-256 of the ORIGINAL files (the browser may resize before sending)."""
    model = model if model in MODELS else ocr.MODEL
    try:
        client_hashes = json.loads(hashes)
    except ValueError:
        client_hashes = []
    out = []
    for i, f in enumerate(files):
        data = await f.read()
        sha = (client_hashes[i] if i < len(client_hashes) and client_hashes[i] else hashlib.sha256(data).hexdigest())
        uid = uuid.uuid4().hex[:12]
        prev = q("SELECT id FROM uploads WHERE sha256=? AND status != 'duplicate' ORDER BY created_at LIMIT 1",
                 (sha,), one=True)
        ext = os.path.splitext(f.filename or "")[1].lower() or ".jpg"
        path = os.path.join(UPLOAD_DIR, uid + ext)
        if prev:  # exact same photo already uploaded -> don't OCR again
            execute("INSERT INTO uploads (id, sha256, filename, path, model, status, duplicate_of, created_at, finished_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (uid, sha, f.filename, "", model, "duplicate", prev["id"], now(), now()))
            out.append({"id": uid, "status": "duplicate"})
            continue
        with open(path, "wb") as fh:
            fh.write(data)
        execute("INSERT INTO uploads (id, sha256, filename, path, model, status, created_at) VALUES (?,?,?,?,?,?,?)",
                (uid, sha, f.filename, path, model, "queued", now()))
        enqueue(uid)
        out.append({"id": uid, "status": "queued"})
    return {"uploads": out}


@app.get("/api/uploads")
def list_uploads(limit: int = 200):
    rows = q("SELECT id, filename, model, status, error, n_cards, usage, duplicate_of, created_at, finished_at"
             " FROM uploads ORDER BY created_at DESC LIMIT ?", (limit,))
    for r in rows:
        r["usage"] = json.loads(r["usage"]) if r["usage"] else None
    return rows


@app.post("/api/uploads/{upload_id}/retry")
def retry_upload(upload_id: str, model: str = Form("")):
    up = q("SELECT * FROM uploads WHERE id=?", (upload_id,), one=True)
    if not up or not up["path"]:
        raise HTTPException(404)
    if up["status"] in ("queued", "processing"):
        raise HTTPException(409, "Đang xử lý")
    with _save_lock:
        old = q("SELECT id, crop FROM records WHERE upload_id=?", (upload_id,))
        execute("DELETE FROM records WHERE upload_id=?", (upload_id,))
        for r in old:
            recheck_dependents(r["id"])
    execute("UPDATE uploads SET status='queued', error=NULL, n_cards=0, model=? WHERE id=?",
            (model if model in MODELS else up["model"], upload_id))
    enqueue(upload_id)
    return {"ok": True}


def _remove_file(path: str | None):
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


@app.delete("/api/uploads/{upload_id}")
def delete_upload(upload_id: str):
    """Delete a photo, the cards read from it and their crops. Duplicate-photo markers pointing at it go too."""
    up = q("SELECT * FROM uploads WHERE id=?", (upload_id,), one=True)
    if not up:
        raise HTTPException(404)
    if up["status"] == "processing":
        raise HTTPException(409, "Ảnh đang được đọc, chờ xong rồi xoá")
    with _save_lock:
        old = q("SELECT id, crop FROM records WHERE upload_id=?", (upload_id,))
        execute("DELETE FROM records WHERE upload_id=?", (upload_id,))
        for r in old:
            recheck_dependents(r["id"])
            _remove_file(os.path.join(CROP_DIR, r["crop"]) if r["crop"] else None)
        execute("DELETE FROM uploads WHERE id=? OR duplicate_of=?", (upload_id, upload_id))
    _remove_file(upload_path(up))
    return {"ok": True, "deleted_records": len(old)}


@app.get("/api/uploads/{upload_id}/image")
def upload_image(upload_id: str):
    path = upload_path(q("SELECT path FROM uploads WHERE id=?", (upload_id,), one=True))
    if not path or not os.path.exists(path):
        raise HTTPException(404)
    return FileResponse(path)


def _record_out(r):
    r["confidence"] = json.loads(r["confidence"] or "{}")
    r["warnings"] = json.loads(r["warnings"] or "[]")
    return r


@app.get("/api/records")
def list_records():
    return [_record_out(r) for r in q("SELECT * FROM records ORDER BY id DESC")]


@app.get("/api/stats")
def stats():
    s = q("""SELECT COUNT(*) total,
             SUM(status='duplicate') dup,
             SUM(status='verified') verified,
             SUM(status='new' AND warnings != '[]') need_review
             FROM records""", one=True)
    u = q("""SELECT SUM(status IN ('queued','processing')) pending, SUM(status='error') errors,
             SUM(status='duplicate') dup_images FROM uploads""", one=True)
    return {**{k: v or 0 for k, v in s.items()}, **{k: v or 0 for k, v in u.items()}}


class RecordPatch(BaseModel):
    ten: str | None = None
    lop: str | None = None
    truong: str | None = None
    sdt: str | None = None
    quan_tam: str | None = None
    status: str | None = None  # 'verified' | 'new' | 'not_duplicate'


@app.patch("/api/records/{rid}")
def patch_record(rid: int, p: RecordPatch):
    r = q("SELECT * FROM records WHERE id=?", (rid,), one=True)
    if not r:
        raise HTTPException(404)
    fields = p.model_dump(exclude_unset=True)
    status = fields.pop("status", None)
    if fields:
        edited = ocr.normalize_card({**r, **fields, "confidence": {k: 1 for k in ("ten", "lop", "truong", "sdt", "quan_tam")}})
        for k in ("ten", "lop", "truong", "sdt", "quan_tam"):
            r[k] = edited[k]
        r["warnings"] = json.dumps(edited["warnings"], ensure_ascii=False)
        r["edited"] = 1
    with _save_lock:
        if status == "not_duplicate":
            r["status"], r["duplicate_of"], r["dup_reason"] = "new", None, None
        elif status in ("verified", "new"):
            r["status"] = status
        if fields and status != "not_duplicate":
            # content changed -> re-evaluate duplicates
            dup, reason = find_duplicate(r, exclude_id=rid)
            if dup:
                r["status"], r["duplicate_of"], r["dup_reason"] = "duplicate", dup, reason
            elif r["status"] == "duplicate":
                r["status"], r["duplicate_of"], r["dup_reason"] = "new", None, None
        execute("""UPDATE records SET ten=?, lop=?, truong=?, sdt=?, quan_tam=?, warnings=?, status=?, duplicate_of=?,
                   dup_reason=?, edited=?, updated_at=? WHERE id=?""",
                (r["ten"], r["lop"], r["truong"], r["sdt"], r["quan_tam"], r["warnings"], r["status"],
                 r["duplicate_of"], r["dup_reason"], r["edited"], now(), rid))
    return _record_out(q("SELECT * FROM records WHERE id=?", (rid,), one=True))


@app.delete("/api/records/{rid}")
def delete_record(rid: int):
    with _save_lock:
        execute("DELETE FROM records WHERE id=?", (rid,))
        recheck_dependents(rid)
    return {"ok": True}


@app.get("/api/export.csv")
def export_csv(include_duplicates: bool = False):
    rows = q("SELECT * FROM records ORDER BY id" if include_duplicates
             else "SELECT * FROM records WHERE status != 'duplicate' ORDER BY id")
    buf = io.StringIO()
    buf.write("﻿")  # BOM so Excel opens UTF-8 Vietnamese correctly
    w = csv.writer(buf)
    w.writerow(["ID", "Họ tên", "Lớp", "Trường", "SĐT/Zalo", "Quan tâm", "Trạng thái", "Cảnh báo", "Ghi chú OCR",
                "Thời gian"])
    for r in rows:
        qt = ", ".join(ocr.INTEREST.get(k, k) for k in (r["quan_tam"] or "").split(",") if k)
        w.writerow([r["id"], r["ten"], r["lop"], r["truong"],
                    f'="{r["sdt"]}"' if r["sdt"] else "",  # keep leading 0 in Excel
                    qt, {"new": "Mới", "verified": "Đã duyệt", "duplicate": "Trùng"}.get(r["status"], r["status"]),
                    "; ".join(json.loads(r["warnings"] or "[]")), r["ghi_chu"], r["created_at"]])
    name = f"phieu-visa-{time.strftime('%Y%m%d-%H%M')}.csv"
    return StreamingResponse(iter([buf.getvalue().encode("utf-8")]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/export.xlsx")
def export_xlsx(month: str = "", include_duplicates: bool = False):
    """month: 'YYYY-MM' to export only cards entered that month (empty = everything)."""
    sql, args = "SELECT * FROM records WHERE 1=1", []
    if not include_duplicates:
        sql += " AND status != 'duplicate'"
    if re.fullmatch(r"\d{4}-\d{2}", month):
        sql += " AND substr(created_at, 1, 7) = ?"
        args.append(month)
    data = export_xlsx_mod.build_workbook(q(sql + " ORDER BY id", args))
    label = f"Tháng {int(month[5:])}-{month[:4]}" if month else time.strftime("%d-%m-%Y")
    name = f"Data phiếu visa {label}.xlsx"
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=\"phieu-visa.xlsx\"; filename*=UTF-8''{quote(name)}"})


app.mount("/crops", StaticFiles(directory=CROP_DIR), name="crops")
app.mount("/", StaticFiles(directory=os.path.join(BASE, "static"), html=True), name="static")

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8000")))
