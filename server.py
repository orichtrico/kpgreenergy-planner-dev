import os
import json
import re
import csv
import io
import time
import hashlib
import threading
import requests
from datetime import datetime, date
from typing import Optional, List, Any, Union, Dict
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from engine import ProjectEngine, bkk_now, bkk_today
from ops_intel import OperationsIntelEngine

app = FastAPI(title="KPGreenergy Planner", version="1.0.0")

# Security Credentials & Web App Configurations (Supports Render Environment Variables)
EDITOR_PASSWORD = os.environ.get("EDITOR_PASSWORD", "KPGEditor")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "kpg_sec_webhook_2026")
DEFAULT_WEBAPP_URL = os.environ.get(
    "DEFAULT_WEBAPP_URL",
    "https://script.google.com/macros/s/AKfycbwMUfDT-vTvYdVkfEJ_4CZ80CwH4DLHXR93jVAPU_vPiUFDurz3dsDxg33NVSnzbHI4sA/exec"
)

# Enable CORS with sensible origins and Render domain regex support
ALLOWED_ORIGINS = [
    "https://kpg-planner.duckdns.org",
    "https://kpgreenergy-planner-dev01.onrender.com",
    "https://script.google.com",
    "https://script.googleusercontent.com",
    "https://liff.line.me",
    "http://127.0.0.1:8000",
    "http://localhost:8000",
    "http://127.0.0.1",
    "http://localhost"
]
cors_env = os.environ.get("CORS_ORIGINS", "")
if cors_env:
    ALLOWED_ORIGINS = [o.strip() for o in cors_env.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=r"https://.*\.onrender\.com",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Force No-Cache for all responses to prevent stale browser cache
@app.middleware("http")
async def add_no_cache_header(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


# Initialize Engine & Read-Only Operations Intelligence Engine
engine = ProjectEngine()
ops_intel = OperationsIntelEngine(engine)

def safe_parse_progress_pct(val, fallback: Optional[float] = None) -> Optional[float]:
    """
    Robustly parses progress percentage values from string, float, or int.
    Properly handles '%' strings like '1.00%' -> 0.01 and '0.60%' -> 0.006.
    """
    if val is None:
        return fallback
    if isinstance(val, (int, float)):
        v = float(val)
        return v / 100.0 if v > 1.0 else max(0.0, min(1.0, v))
    s = str(val).strip()
    if not s or s == "-":
        return fallback
    has_pct = "%" in s
    clean = s.replace("%", "").replace(" ", "").strip()
    if "," in clean and "." not in clean:
        clean = clean.replace(",", ".")
    elif "," in clean and "." in clean:
        clean = clean.replace(",", "")
    try:
        v = float(clean)
        if has_pct or v > 1.0:
            return max(0.0, min(1.0, v / 100.0))
        return max(0.0, min(1.0, v))
    except (ValueError, TypeError):
        return fallback


class SyncQueueManager:
    """
    Manages pending sync operations to Google Sheet with automatic retry and brief in-flight protection.
    """
    def __init__(self):
        self.pending_milestones = {}  # key: f"{prj_id}:{m_name}" -> dict
        self.pending_issues = {}      # key: issue_id -> dict
        self.pending_projects = {}    # key: project_name_lower -> dict
        self.lock = threading.Lock()

    def record_milestone_edit(self, project_id: str, milestone_name: str, payload: dict):
        key = f"{project_id}:{milestone_name}".strip().lower()
        with self.lock:
            self.pending_milestones[key] = {
                "project_id": project_id,
                "milestone_name": milestone_name,
                "payload": payload,
                "timestamp": time.time(),
                "synced": False,
                "retries": 0
            }

    def mark_milestone_synced(self, project_id: str, milestone_name: str):
        key = f"{project_id}:{milestone_name}".strip().lower()
        with self.lock:
            if key in self.pending_milestones:
                self.pending_milestones[key]["synced"] = True
                self.pending_milestones[key]["synced_at"] = time.time()

    def clear_milestone_protection(self, project_id: str, milestone_name: str):
        key = f"{project_id}:{milestone_name}".strip().lower()
        with self.lock:
            if key in self.pending_milestones:
                del self.pending_milestones[key]

    def is_milestone_protected(self, project_id: str, milestone_name: str) -> bool:
        key = f"{project_id}:{milestone_name}".strip().lower()
        with self.lock:
            item = self.pending_milestones.get(key)
            if not item:
                return False
            # Protect while web writeback is actively in-flight (up to 25s max)
            if not item.get("synced", False):
                return (time.time() - item.get("timestamp", 0)) < 25
            # Brief 10-second grace window after writeback completes for CSV cache propagation
            synced_at = item.get("synced_at", 0)
            return (time.time() - synced_at) < 10

    def record_project_create(self, project_name: str, payload: dict):
        key = str(project_name).strip().lower()
        if not key:
            return
        with self.lock:
            self.pending_projects[key] = {
                "project_name": project_name,
                "payload": payload,
                "timestamp": time.time(),
                "synced": False,
                "retries": 0
            }

    def mark_project_synced(self, project_name: str):
        key = str(project_name).strip().lower()
        with self.lock:
            if key in self.pending_projects:
                self.pending_projects[key]["synced"] = True
                self.pending_projects[key]["synced_at"] = time.time()

    def is_project_protected(self, project_name: str) -> bool:
        key = str(project_name).strip().lower()
        with self.lock:
            item = self.pending_projects.get(key)
            if not item:
                return False
            if not item.get("synced", False):
                return (time.time() - item.get("timestamp", 0)) < 300
            return (time.time() - item.get("synced_at", 0)) < 60

    def record_issue_edit(self, issue_id: str, payload: dict):
        iid = str(issue_id).strip()
        with self.lock:
            self.pending_issues[iid] = {
                "issue_id": iid,
                "payload": payload,
                "timestamp": time.time(),
                "synced": False,
                "retries": 0
            }

    def mark_issue_synced(self, issue_id: str):
        iid = str(issue_id).strip()
        with self.lock:
            if iid in self.pending_issues:
                self.pending_issues[iid]["synced"] = True
                self.pending_issues[iid]["synced_at"] = time.time()


sync_manager = SyncQueueManager()
engine.sync_manager = sync_manager

# Data Version for Real-Time Auto Sync across open tabs
DATA_VERSION = 1
LAST_UPDATE_TIME = bkk_now().strftime("%Y-%m-%d %H:%M:%S")
LAST_SHEET_SYNC_TIME = 0
LAST_ISSUES_SYNC_TIME = 0
LAST_PHOTOS_SYNC_TIME = 0
IS_SYNCING_SHEET = False

def notify_data_updated():
    global DATA_VERSION, LAST_UPDATE_TIME
    DATA_VERSION += 1
    LAST_UPDATE_TIME = bkk_now().strftime("%Y-%m-%d %H:%M:%S")

def sync_issues_from_sheet() -> int:
    target_url = getattr(engine, "google_sheet_webapp_url", "") or DEFAULT_WEBAPP_URL
    if not target_url or "script.google.com" not in target_url:
        return 0
    try:
        url = target_url + ("&" if "?" in target_url else "?") + "action=get_issues"
        resp = requests.get(url, timeout=15, allow_redirects=True)
        if resp.status_code == 200:
            res_json = resp.json()
            if res_json.get("status") == "success":
                issues_list = res_json.get("issues", [])
                if issues_list is not None:
                    engine.set_issues_from_sheet(issues_list)
                    print(f"[SheetSync] Synced {len(issues_list)} issues from Google Sheet (Clean 1:1 match).")
                    return len(issues_list)
    except Exception as e:
        print(f"[SheetSync Warning] Failed to sync issues from sheet: {e}")
    return 0

def sync_photos_from_sheet() -> int:
    target_url = getattr(engine, "google_sheet_webapp_url", "") or DEFAULT_WEBAPP_URL
    if not target_url or "script.google.com" not in target_url:
        return 0
    try:
        url = target_url + ("&" if "?" in target_url else "?") + "action=get_photos"
        resp = requests.get(url, timeout=18, allow_redirects=True)
        if resp.status_code == 200:
            res_json = resp.json()
            if res_json.get("status") == "success":
                photos_list = res_json.get("photos", [])
                if isinstance(photos_list, list) and photos_list:
                    updated = engine.set_photos_from_sheet(photos_list)
                    if updated > 0:
                        print(f"[SheetSync] Synced {updated} photo slots from Google Sheet Project_Photos.")
                    return updated
    except Exception as e:
        print(f"[SheetSync Warning] Failed to sync photos from sheet: {e}")
    return 0

def do_sheet_sync(force_issues: bool = False) -> int:
    global LAST_SHEET_SYNC_TIME, LAST_ISSUES_SYNC_TIME, LAST_PHOTOS_SYNC_TIME, IS_SYNCING_SHEET
    if IS_SYNCING_SHEET:
        return 0
    try:
        IS_SYNCING_SHEET = True
        count = engine.sync_from_google_sheet_csv()
        now_t = time.time()
        if force_issues or (now_t - LAST_ISSUES_SYNC_TIME) >= 60:
            sync_issues_from_sheet()
            LAST_ISSUES_SYNC_TIME = now_t
        photo_changes = 0
        if force_issues or (now_t - LAST_PHOTOS_SYNC_TIME) >= 180:
            photo_changes = sync_photos_from_sheet()
            LAST_PHOTOS_SYNC_TIME = now_t
        if count > 0 or photo_changes > 0:
            notify_data_updated()
            print(f"[SheetSync] Real-time synced {count} project changes, {photo_changes} photo changes (v{DATA_VERSION}).")
        LAST_SHEET_SYNC_TIME = now_t
        return count
    except Exception as e:
        print(f"[SheetSync] Error syncing from Google Sheet: {e}")
        return 0
    finally:
        IS_SYNCING_SHEET = False

def trigger_background_sheet_sync():
    threading.Thread(target=do_sheet_sync, kwargs={"force_issues": True}, daemon=True).start()

def background_periodic_sync():
    """
    Polls Google Sheet (MASTER + Progress) every 12 seconds so any edit made directly in Google Sheet
    automatically updates the live web dashboard in real-time (even without Apps Script triggers).
    """
    while True:
        time.sleep(12)  # Real-time sync every 12 seconds
        try:
            do_sheet_sync(force_issues=False)
        except:
            pass

def background_retry_worker():
    while True:
        time.sleep(20)  # Retry pending queue every 20 seconds
        target_write_url = getattr(engine, "google_sheet_webapp_url", "") or DEFAULT_WEBAPP_URL
        if not target_write_url or "script.google.com" not in target_write_url:
            continue

        # 1. Retry pending milestones
        with sync_manager.lock:
            m_items = [
                (k, dict(v)) for k, v in sync_manager.pending_milestones.items()
                if not v.get("synced", False) and v.get("retries", 0) < 15
            ]

        for k, item in m_items:
            payload = item["payload"]
            try:
                resp = requests.post(target_write_url, json=payload, timeout=18, allow_redirects=True)
                if resp.status_code == 200:
                    rj = resp.json()
                    if rj.get("status") == "success":
                        sync_manager.mark_milestone_synced(payload["project_id"], payload["milestone_name"])
                        print(f"[RetrySync] Milestone synced: {k}")
                        continue
                with sync_manager.lock:
                    if k in sync_manager.pending_milestones:
                        sync_manager.pending_milestones[k]["retries"] += 1
            except Exception as e:
                with sync_manager.lock:
                    if k in sync_manager.pending_milestones:
                        sync_manager.pending_milestones[k]["retries"] += 1
                print(f"[RetrySync Warning] Milestone {k} retry failed: {e}")

        # 2. Retry pending issues
        with sync_manager.lock:
            i_items = [
                (iid, dict(v)) for iid, v in sync_manager.pending_issues.items()
                if not v.get("synced", False) and v.get("retries", 0) < 15
            ]

        for iid, item in i_items:
            payload = item["payload"]
            try:
                resp = requests.post(target_write_url, json=payload, timeout=18, allow_redirects=True)
                if resp.status_code == 200:
                    rj = resp.json()
                    if rj.get("status") == "success":
                        sync_manager.mark_issue_synced(iid)
                        print(f"[RetrySync] Issue synced: {iid}")
                        continue
                with sync_manager.lock:
                    if iid in sync_manager.pending_issues:
                        sync_manager.pending_issues[iid]["retries"] += 1
            except Exception as e:
                with sync_manager.lock:
                    if iid in sync_manager.pending_issues:
                        sync_manager.pending_issues[iid]["retries"] += 1
                print(f"[RetrySync Warning] Issue {iid} retry failed: {e}")

        # 3. Retry pending newly created projects
        with sync_manager.lock:
            p_items = [
                (pk, dict(v)) for pk, v in sync_manager.pending_projects.items()
                if not v.get("synced", False) and v.get("retries", 0) < 15
            ]

        for pk, item in p_items:
            payload = item["payload"]
            try:
                resp = requests.post(target_write_url, json=payload, timeout=25, allow_redirects=True)
                if resp.status_code == 200:
                    rj = resp.json()
                    if rj.get("status") == "success":
                        sync_manager.mark_project_synced(item["project_name"])
                        print(f"[RetrySync] New project synced to sheet: {item['project_name']}")
                        continue
                with sync_manager.lock:
                    if pk in sync_manager.pending_projects:
                        sync_manager.pending_projects[pk]["retries"] += 1
            except Exception as e:
                with sync_manager.lock:
                    if pk in sync_manager.pending_projects:
                        sync_manager.pending_projects[pk]["retries"] += 1
                print(f"[RetrySync Warning] Project {pk} retry failed: {e}")

@app.on_event("startup")
async def on_startup():
    # Sync latest Google Sheet on server startup
    print("[Startup] Triggering initial Google Sheet sync in background...")
    trigger_background_sheet_sync()
    threading.Thread(target=background_periodic_sync, daemon=True).start()
    threading.Thread(target=background_retry_worker, daemon=True).start()

@app.get("/api/live-status")
async def get_live_status():
    global DATA_VERSION, LAST_UPDATE_TIME
    return {
        "version": DATA_VERSION,
        "last_update": LAST_UPDATE_TIME
    }

@app.get("/api/sync-latest")
@app.post("/api/sync-latest")
async def sync_latest_endpoint():
    count = do_sheet_sync()
    return {
        "success": True, 
        "updated_projects": count, 
        "version": DATA_VERSION,
        "message": f"ซิงค์ข้อมูลล่าสุดจาก Google Sheet สำเร็จเรียบร้อยแล้ว ({count} โครงการ)"
    }

# Ensure static directory exists
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
os.makedirs(STATIC_DIR, exist_ok=True)

# Mount static files
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Pydantic models for requests
class MilestoneUpdateRequest(BaseModel):
    project_id: str
    milestone_name: str
    actual_pct: float
    actual_start: Optional[str] = None
    actual_finish: Optional[str] = None
    planned_start: Optional[str] = None
    planned_finish: Optional[str] = None
    note: Optional[str] = None
    updated_by: Optional[str] = "Web Editor"
    password: Optional[str] = None
    sheet_url: Optional[str] = None

class IssueCreateRequest(BaseModel):
    project_id: Optional[str] = ""
    site_name: Optional[str] = ""
    lot: Optional[str] = ""
    week: Optional[str] = ""
    start_date: Optional[str] = ""
    end_date: Optional[str] = None
    category: Optional[str] = "งานทั่วไป"
    description: str
    action_plan: Optional[str] = ""
    status: Optional[str] = "IN_PROGRESS"
    severity: Optional[str] = "MEDIUM"
    reported_by: Optional[str] = "วิศวกรหน้างาน"
    password: Optional[str] = ""

class IssueUpdateRequest(BaseModel):
    project_id: Optional[str] = None
    site_name: Optional[str] = None
    lot: Optional[str] = None
    week: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    action_plan: Optional[str] = None
    status: Optional[str] = None
    description: Optional[str] = None
    category: Optional[str] = None
    severity: Optional[str] = None
    reported_by: Optional[str] = None
    password: Optional[str] = ""

class PhotoUploadRequest(BaseModel):
    project_id: str
    project_name: Optional[str] = None
    slot: int
    title: Optional[str] = None
    image_base64: Optional[str] = None
    photo_url: Optional[str] = None
    drive_file_id: Optional[str] = None
    date: Optional[str] = None
    caption: Optional[str] = None
    updated_by: Optional[str] = "วิศวกรหน้างาน"
    password: Optional[str] = ""

class ProjectCreateRequest(BaseModel):
    name: str
    order_no: Optional[Union[int, str]] = None
    lot: Optional[str] = "Lot 1"
    capacity_kwp: Optional[float] = 100.0
    business_unit: Optional[str] = "ทั่วไป"
    installation_type: Optional[str] = "Solar Rooftop"
    voltage_level: Optional[str] = "LV"
    type_code: Optional[int] = None
    planned_start: Optional[str] = None
    planned_finish: Optional[str] = None
    password: Optional[str] = ""
    milestones: Optional[List[Dict[str, Any]]] = None




# =========================================================================
# SILENT PRIVATE VISITOR TELEMETRY (OWNER-ONLY EMAIL VIA APPS SCRIPT)
# =========================================================================
_VISITOR_LOCK = threading.Lock()
_GEOIP_CACHE: Dict[str, Dict[str, Any]] = {}
_VISITOR_LAST_PING: Dict[str, float] = {}
_VISITOR_LAST_EMAIL: Dict[str, float] = {}
_IP_TO_DEVICE_ID: Dict[str, str] = {}

VISITOR_INSTANT_COOLDOWN_SEC = int(os.environ.get("VISITOR_INSTANT_COOLDOWN_SEC", "1800"))  # 30 min per IP+Device
VISITOR_LOG_DEDUP_SEC = int(os.environ.get("VISITOR_LOG_DEDUP_SEC", "300"))                # 5 min for plain refresh
VISITOR_EDIT_COOLDOWN_SEC = int(os.environ.get("VISITOR_EDIT_COOLDOWN_SEC", "120"))        # 2 min for edits

_BOT_UA_KEYWORDS = (
    "bot", "crawler", "spider", "slurp", "headless", "lighthouse",
    "uptimerobot", "pingdom", "statuscake", "healthcheck", "kube-probe",
    "render/", "google-apps-script", "python-requests", "curl/", "wget/",
    "go-http-client", "axios/", "facebookexternalhit", "whatsapp",
    "slackbot", "discordbot", "telegrambot", "ahrefs", "semrush",
    "bytespider", "petalbot", "mj12bot", "dataprovider", "censys", "zgrab"
)

def _extract_client_ip(request: Request) -> str:
    try:
        headers = request.headers
        for hdr in ("cf-connecting-ip", "true-client-ip", "x-forwarded-for", "x-real-ip"):
            val = headers.get(hdr)
            if val:
                first_ip = val.split(",")[0].strip()
                if first_ip:
                    return first_ip
        if request.client and request.client.host:
            return str(request.client.host).strip()
    except Exception:
        pass
    return "unknown"

def _is_private_ip(ip: str) -> bool:
    if not ip or ip in ("unknown", "localhost", "::1", "0.0.0.0"):
        return True
    if ip.startswith(("127.", "10.", "192.168.", "169.254.", "fc", "fd", "fe80:")):
        return True
    if ip.startswith("172."):
        try:
            second = int(ip.split(".")[1])
            if 16 <= second <= 31:
                return True
        except Exception:
            pass
    return False

def _is_automated_bot(ua: str, ip: str) -> bool:
    ua_l = (ua or "").lower()
    if not ua_l:
        return True
    # LINE in-app browser is a real human user
    if "line/" in ua_l or "liff" in ua_l:
        return False
    for kw in _BOT_UA_KEYWORDS:
        if kw in ua_l:
            return True
    return False

def _parse_user_agent(ua: str) -> Dict[str, Any]:
    s = ua or ""
    sl = s.lower()
    is_line = ("line/" in sl or "liff" in sl)
    is_fb = ("fban" in sl or "fbav" in sl)

    if "iphone" in sl:
        os_name = "iPhone (iOS)"
    elif "ipad" in sl:
        os_name = "iPad (iPadOS)"
    elif "android" in sl:
        os_name = "Android"
    elif "windows" in sl:
        os_name = "Windows PC"
    elif "macintosh" in sl or "mac os x" in sl:
        os_name = "Mac (macOS)"
    elif "linux" in sl:
        os_name = "Linux"
    else:
        os_name = "อุปกรณ์อื่นๆ"

    if is_line:
        browser = "แอป LINE"
    elif is_fb:
        browser = "แอป Facebook"
    elif "edg/" in sl or "edge/" in sl:
        browser = "Edge"
    elif "samsungbrowser" in sl:
        browser = "Samsung Internet"
    elif "opr/" in sl or "opera" in sl:
        browser = "Opera"
    elif "firefox/" in sl or "fxios/" in sl:
        browser = "Firefox"
    elif "chrome/" in sl or "crios/" in sl:
        browser = "Chrome"
    elif "safari/" in sl:
        browser = "Safari"
    else:
        browser = "Browser"

    label = f"{os_name} • {browser}"
    return {
        "os": os_name,
        "browser": browser,
        "is_line_app": is_line,
        "label": label
    }

def _lookup_geoip(ip: str) -> Dict[str, str]:
    if _is_private_ip(ip):
        return {"isp": "Local / Private Network", "location": "Localhost", "network_type": "Internal"}

    now_ts = time.time()
    with _VISITOR_LOCK:
        cached = _GEOIP_CACHE.get(ip)
        if cached and (now_ts - cached.get("_ts", 0)) < 86400:
            return {
                "isp": cached.get("isp", "-"),
                "location": cached.get("location", "-"),
                "network_type": cached.get("network_type", "-")
            }

    result = {"isp": "-", "location": "-", "network_type": "-"}
    try:
        r = requests.get(
            f"http://ip-api.com/json/{ip}?fields=status,country,regionName,city,isp,org,mobile",
            timeout=3
        )
        if r.status_code == 200:
            j = r.json()
            if j.get("status") == "success":
                isp = (j.get("isp") or j.get("org") or "-").strip()
                loc_parts = [p for p in [j.get("city"), j.get("regionName"), j.get("country")] if p]
                # Deduplicate adjacent identical names (e.g. Bangkok, Bangkok)
                dedup_loc = []
                for p in loc_parts:
                    if not dedup_loc or dedup_loc[-1].lower() != str(p).lower():
                        dedup_loc.append(str(p))
                result["isp"] = isp
                result["location"] = ", ".join(dedup_loc) if dedup_loc else "-"
                result["network_type"] = "เน็ตมือถือ (Mobile)" if j.get("mobile") else "Wi-Fi / เน็ตบ้าน-ออฟฟิศ"
    except Exception:
        pass

    if result["isp"] == "-":
        try:
            r2 = requests.get(f"https://ipwho.is/{ip}", timeout=3)
            if r2.status_code == 200:
                j2 = r2.json()
                if j2.get("success"):
                    conn = j2.get("connection") or {}
                    result["isp"] = (conn.get("isp") or conn.get("org") or "-").strip()
                    loc_parts = [p for p in [j2.get("city"), j2.get("region"), j2.get("country")] if p]
                    dedup_loc = []
                    for p in loc_parts:
                        if not dedup_loc or dedup_loc[-1].lower() != str(p).lower():
                            dedup_loc.append(str(p))
                    result["location"] = ", ".join(dedup_loc) if dedup_loc else "-"
        except Exception:
            pass

    with _VISITOR_LOCK:
        if len(_GEOIP_CACHE) > 500:
            _GEOIP_CACHE.clear()
        _GEOIP_CACHE[ip] = dict(result, _ts=now_ts)
    return result

def record_private_visitor_event(
    request: Request,
    event_type: str = "visit",
    page_label: str = "Dashboard หลัก",
    action_detail: str = "เปิดใช้งานหน้าเว็บ",
    device_id: str = "",
    screen_str: str = "",
    referrer_str: str = ""
):
    """
    Silently captures visitor IP + Device + GeoIP and forwards to Google Apps Script
    for owner-only private Email alerts & midnight Daily Digest. Never blocks response.
    """
    try:
        ip = _extract_client_ip(request)
        ua = request.headers.get("user-agent", "")
        if event_type == "visit" and _is_automated_bot(ua, ip):
            return

        cid = str(device_id or request.headers.get("x-kpg-cid") or "").strip()[:32]
        with _VISITOR_LOCK:
            if cid:
                _IP_TO_DEVICE_ID[ip] = cid
                if len(_IP_TO_DEVICE_ID) > 500:
                    _IP_TO_DEVICE_ID.clear()
            else:
                cid = _IP_TO_DEVICE_ID.get(ip) or ("IP-" + hashlib.md5(f"{ip}|{ua}".encode("utf-8", errors="ignore")).hexdigest()[:6].upper())

            now_ts = time.time()
            session_key = f"{ip}|{cid}"
            ping_key = f"{session_key}|{event_type}|{page_label}"

            # Avoid duplicate pings from rapid page refreshes within 5 minutes
            if event_type == "visit":
                last_ping = _VISITOR_LAST_PING.get(ping_key, 0)
                if (now_ts - last_ping) < VISITOR_LOG_DEDUP_SEC:
                    return
                _VISITOR_LAST_PING[ping_key] = now_ts
                last_email = _VISITOR_LAST_EMAIL.get(session_key, 0)
                should_send_instant = (now_ts - last_email) >= VISITOR_INSTANT_COOLDOWN_SEC
                if should_send_instant:
                    _VISITOR_LAST_EMAIL[session_key] = now_ts
            else:
                edit_email_key = f"edit|{session_key}"
                last_edit_email = _VISITOR_LAST_EMAIL.get(edit_email_key, 0)
                should_send_instant = (now_ts - last_edit_email) >= VISITOR_EDIT_COOLDOWN_SEC
                if should_send_instant:
                    _VISITOR_LAST_EMAIL[edit_email_key] = now_ts

            if len(_VISITOR_LAST_PING) > 1000:
                _VISITOR_LAST_PING.clear()
            if len(_VISITOR_LAST_EMAIL) > 1000:
                _VISITOR_LAST_EMAIL.clear()

        target_url = getattr(engine, "google_sheet_webapp_url", "") or DEFAULT_WEBAPP_URL
        if not target_url or "script.google.com" not in target_url:
            return

        ua_info = _parse_user_agent(ua)
        ts_str = bkk_now().strftime("%Y-%m-%d %H:%M:%S")

        def _dispatch():
            try:
                geo = _lookup_geoip(ip)
                payload = {
                    "action": "visitor_alert",
                    "secret": WEBHOOK_SECRET,
                    "event_type": event_type,
                    "timestamp": ts_str,
                    "ip": ip,
                    "device_id": cid,
                    "device_label": ua_info["label"],
                    "os": ua_info["os"],
                    "browser": ua_info["browser"],
                    "is_line_app": ua_info["is_line_app"],
                    "isp": geo.get("isp", "-"),
                    "location": geo.get("location", "-"),
                    "network_type": geo.get("network_type", "-"),
                    "page": page_label,
                    "action_detail": action_detail[:200],
                    "screen": str(screen_str or "")[:32],
                    "referrer": str(referrer_str or "")[:180],
                    "send_instant": should_send_instant
                }
                requests.post(target_url, json=payload, timeout=15, allow_redirects=True)
            except Exception:
                pass

        threading.Thread(target=_dispatch, daemon=True).start()
    except Exception:
        pass


@app.post("/api/telemetry/ping")
async def telemetry_ping(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    cid = str(body.get("cid") or "").strip()
    page_raw = str(body.get("page") or "/").strip()
    page_label = "LINE LIFF Form" if "liff" in page_raw.lower() else "Dashboard หลัก"
    screen_str = str(body.get("screen") or "").strip()
    ref_str = str(body.get("ref") or "").strip()
    record_private_visitor_event(
        request=request,
        event_type="visit",
        page_label=page_label,
        action_detail="เปิดใช้งานหน้าเว็บ",
        device_id=cid,
        screen_str=screen_str,
        referrer_str=ref_str
    )
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
async def serve_index():
    index_path = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_path):
        with open(index_path, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    return HTMLResponse(content="<h1>KPGreenergy Planner Running</h1>")

@app.get("/index.html", response_class=HTMLResponse)
async def serve_index_html():
    return await serve_index()

@app.get("/liff", response_class=HTMLResponse)
async def serve_liff():
    liff_path = os.path.join(STATIC_DIR, "liff.html")
    if os.path.exists(liff_path):
        with open(liff_path, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    return HTMLResponse(content="<h1>LINE LIFF Form</h1>")

@app.get("/liff.html", response_class=HTMLResponse)
async def serve_liff_html():
    return await serve_liff()

@app.get("/api/debug-log")
async def debug_log(err: str = ""):
    print(f"[FRONTEND JS ERROR] {err}")
    return {"ok": True}

# API Endpoints
@app.get("/api/sheet-alerts")
async def get_sheet_alerts():
    alerts = getattr(engine, "sheet_alerts", []) or []
    err_cnt = sum(1 for a in alerts if a.get("severity") == "error")
    warn_cnt = len(alerts) - err_cnt
    affected_prjs = len(set(a.get("project_id") for a in alerts if a.get("project_id")))
    return {
        "total": len(alerts),
        "error_count": err_cnt,
        "warning_count": warn_cnt,
        "affected_projects": affected_prjs,
        "alerts": alerts
    }

@app.get("/api/overview")
async def get_overview():
    if engine.ensure_daily_metrics_fresh():
        engine.save_to_cache()
    projects = engine.projects
    total_projects = len(projects)
    total_capacity = sum(p.get("capacity_kwp", 0.0) for p in projects)
    
    completed_count = sum(1 for p in projects if p.get("status") == "COMPLETED")
    delayed_count = sum(1 for p in projects if p.get("status") == "DELAYED")
    slight_delay_count = sum(1 for p in projects if p.get("status") == "SLIGHT_DELAY")
    on_track_count = sum(1 for p in projects if p.get("status") in ["ON_TRACK", "SLIGHT_DELAY"])
    
    total_act_weighted = sum(p.get("actual_progress_pct", 0.0) * p.get("capacity_kwp", 0.0) for p in projects)
    total_plan_weighted = sum(p.get("planned_progress_pct", 0.0) * p.get("capacity_kwp", 0.0) for p in projects)
    
    avg_actual = round(total_act_weighted / total_capacity, 2) if total_capacity > 0 else 0.0
    avg_planned = round(total_plan_weighted / total_capacity, 2) if total_capacity > 0 else 0.0
    
    business_units = sorted(list(set(p.get("business_unit") for p in projects if p.get("business_unit"))))
    lots = sorted(list(set(p.get("lot") for p in projects if p.get("lot"))))
    installation_types = sorted(list(set(p.get("installation_type") for p in projects if p.get("installation_type"))))
    
    phases = engine.get_phase_summary()
    energized_summary = engine.get_energized_summary()
    alerts = getattr(engine, "sheet_alerts", []) or []
    err_cnt = sum(1 for a in alerts if a.get("severity") == "error")

    return {
        "total_projects": total_projects,
        "total_capacity_kwp": round(total_capacity, 2),
        "total_capacity_mwp": round(total_capacity / 1000.0, 2),
        "avg_actual_progress_pct": avg_actual,
        "avg_planned_progress_pct": avg_planned,
        "variance_pct": round(avg_actual - avg_planned, 2),
        "completed_count": completed_count,
        "delayed_count": delayed_count,
        "slight_delay_count": slight_delay_count,
        "on_track_count": on_track_count,
        "business_units": business_units,
        "lots": lots,
        "installation_types": installation_types,
        "phases": phases,
        "energized": energized_summary,
        "sheet_alert_count": len(alerts),
        "sheet_error_count": err_cnt,
        "sheet_warning_count": len(alerts) - err_cnt,
        "sheet_alerts": alerts
    }

@app.get("/api/projects")
async def get_projects(
    lot: Optional[str] = None,
    business_unit: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None
):
    if engine.ensure_daily_metrics_fresh():
        engine.save_to_cache()
    results = []
    for p in engine.projects:
        if lot and p.get("lot") != lot:
            continue
        if business_unit and p.get("business_unit") != business_unit:
            continue
        if status and p.get("status") != status:
            continue
        if search:
            q = search.lower().strip()
            name_match = q in p.get("name", "").lower()
            bu_match = q in p.get("business_unit", "").lower()
            lot_match = q in p.get("lot", "").lower()
            if not (name_match or bu_match or lot_match):
                continue
        
        p_alerts = p.get("sheet_alerts", []) or []
        results.append({
            "id": p["id"],
            "name": p["name"],
            "business_unit": p["business_unit"],
            "order_no": p["order_no"],
            "lot": p["lot"],
            "capacity_kwp": p["capacity_kwp"],
            "installation_type": p["installation_type"],
            "type_code": p["type_code"],
            "planned_start": p["planned_start"],
            "planned_finish": p["planned_finish"],
            "actual_start": p["actual_start"],
            "actual_finish": p["actual_finish"],
            "actual_progress_pct": p["actual_progress_pct"],
            "planned_progress_pct": p["planned_progress_pct"],
            "variance_pct": p["variance_pct"],
            "status": p["status"],
            "status_th": p["status_th"],
            "sheet_alert_count": len(p_alerts),
            "sheet_error_count": sum(1 for a in p_alerts if a.get("severity") == "error")
        })
    
    return {"count": len(results), "projects": results}

@app.get("/api/projects/{project_id}")
async def get_project_detail(project_id: str):
    if project_id not in engine.projects_dict:
        raise HTTPException(status_code=404, detail="Project not found")
    return engine.projects_dict[project_id]

def background_sync_new_project_to_sheet(prj: dict):
    """
    Asynchronously notifies Google Apps Script to append the new project row into Google Sheets (Approach C),
    with automatic retry queue and pruning protection.
    """
    target_url = engine.google_sheet_webapp_url or DEFAULT_WEBAPP_URL
    if not target_url or "script.google.com" not in target_url:
        print("[SheetSync NewProject] No valid Google Apps Script Web App URL configured. Skipping sheet writeback.")
        return

    payload = {
        "action": "create_project",
        "project_id": prj.get("id"),
        "order_no": prj.get("order_no"),
        "name": prj.get("name"),
        "lot": prj.get("lot"),
        "capacity_kwp": prj.get("capacity_kwp"),
        "business_unit": prj.get("business_unit"),
        "installation_type": prj.get("installation_type"),
        "voltage_level": prj.get("voltage_level", "LV"),
        "type_code": prj.get("type_code"),
        "planned_start": prj.get("planned_start"),
        "planned_finish": prj.get("planned_finish"),
        "milestones": [
            {
                "name": m.get("name"),
                "weight": m.get("weight"),
                "planned_start": m.get("planned_start"),
                "planned_finish": m.get("planned_finish")
            }
            for m in prj.get("milestones", [])
        ]
    }

    sync_manager.record_project_create(prj.get("name", ""), payload)

    try:
        resp = requests.post(target_url, json=payload, timeout=25, allow_redirects=True)
        print(f"[SheetSync NewProject] Google Sheet webhook response status: {resp.status_code}, body: {resp.text[:200]}")
        if resp.status_code == 200:
            rj = resp.json()
            if rj.get("status") == "success":
                sync_manager.mark_project_synced(prj.get("name", ""))
    except Exception as e:
        print(f"[SheetSync NewProject Warning] Queued for background retry: {e}")

@app.get("/api/cal-progress-weights")
async def get_cal_progress_weights(
    installation_type: str = "Solar Rooftop",
    capacity_kwp: float = 100.0,
    voltage_level: str = "LV"
):
    type_code = engine.resolve_type_code(installation_type, capacity_kwp, voltage_level)
    weights = engine.weight_matrix.get(type_code, engine.weight_matrix.get(1, {}))
    
    vl_clean = str(voltage_level).strip().upper()
    volt_desc = "LV (แรงดันต่ำ - ตู้ MDB เดิม ไม่ใช้หม้อแปลง)" if vl_clean == "LV" else "MV (แรงดันปานกลาง - มีหม้อแปลง Step-Up)"
    
    return {
        "type_code": type_code,
        "installation_type": installation_type,
        "voltage_level": vl_clean,
        "capacity_kwp": capacity_kwp,
        "description": f"Type {type_code}: {installation_type} [{vl_clean}]",
        "voltage_desc": volt_desc,
        "weights": weights,
        "milestones": [
            {
                "index": idx,
                "name": m_name,
                "category": engine.milestone_categories.get(m_name, "งานทั่วไป"),
                "weight": round(weights.get(m_name, 0.0), 4)
            }
            for idx, m_name in enumerate(engine.milestone_names)
        ]
    }

@app.post("/api/projects")
async def create_new_project(req: ProjectCreateRequest, request: Request):
    global DATA_VERSION, LAST_UPDATE_TIME
    
    # Validate password if configured
    if EDITOR_PASSWORD:
        if not req.password or req.password.strip() != EDITOR_PASSWORD:
            raise HTTPException(status_code=401, detail="รหัสผ่านไม่ถูกต้อง (Invalid Editor Password)")

    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="กรุณาระบุชื่อโครงการ (Project name is required)")

    try:
        data = req.dict()
        new_prj = engine.add_new_project(data, trigger_cache_save=True)
        DATA_VERSION += 1
        LAST_UPDATE_TIME = bkk_now().strftime("%Y-%m-%d %H:%M:%S")

        # Asynchronously sync to Google Sheet via Apps Script
        threading.Thread(
            target=background_sync_new_project_to_sheet,
            args=(new_prj,),
            daemon=True
        ).start()

        record_private_visitor_event(
            request=request,
            event_type="edit",
            page_label="Dashboard หลัก",
            action_detail=f"เพิ่มไซต์งานใหม่: {new_prj.get('name', name)} (Lot: {new_prj.get('lot', '-')}, {new_prj.get('capacity_kwp', 0)} kWp)"
        )

        return {
            "success": True,
            "project": new_prj,
            "version": DATA_VERSION,
            "message": f"เพิ่มไซต์งาน '{new_prj['name']}' เข้าสู่ระบบสำเร็จแล้ว"
        }
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        print(f"[CreateProject Error] {e}")
        raise HTTPException(status_code=500, detail=f"เกิดข้อผิดพลาดในการสร้างโครงการ: {e}")

@app.get("/api/phases")
async def get_phases():
    return engine.get_phase_summary()

@app.get("/api/lot-weekly-progress")
async def get_lot_weekly_progress(lot: Optional[str] = None):
    # Filter active projects by lot
    if lot and lot != "ALL":
        target_projects = [p for p in engine.active_projects if p.get("lot") == lot]
    else:
        target_projects = engine.active_projects

    # Get canonical S-curve and category data for this lot
    lot_scurve_data = engine.get_lot_scurve_and_categories(lot)
    scurve_info = lot_scurve_data.get("scurve", {})
    all_weeks = scurve_info.get("weeks", [])
    all_labels = scurve_info.get("labels", [])

    today_str = bkk_today().strftime('%Y-%m-%d')
    current_week_idx = 0
    for idx, w_date in enumerate(all_weeks):
        if today_str >= str(w_date)[:10]:
            current_week_idx = idx

    # Build site list
    sites = []
    for p in target_projects:
        sc = p.get("s_curve", {})
        pw = sc.get("planned_weekly", [])
        aw = sc.get("actual_weekly", [])
        pc = sc.get("planned_cum", [])
        ac = sc.get("actual_cum", [])

        p_weeks = sc.get("weeks", [])
        p_week_map = {str(w)[:10]: i for i, w in enumerate(p_weeks)}

        site_pw = []
        site_aw = []
        site_pc = []
        site_ac = []

        last_pc = 0.0
        last_ac = 0.0
        for gw in all_weeks:
            gw_str = str(gw)[:10]
            if gw_str in p_week_map:
                pi = p_week_map[gw_str]
                raw_pw = pw[pi] if pi < len(pw) else 0.0
                raw_aw = aw[pi] if pi < len(aw) else 0.0
                raw_pc = pc[pi] if pi < len(pc) else last_pc
                raw_ac = ac[pi] if pi < len(ac) else last_ac
                
                val_pw = float(raw_pw) if raw_pw is not None else 0.0
                val_aw = float(raw_aw) if raw_aw is not None else 0.0
                val_pc = float(raw_pc) if raw_pc is not None else last_pc
                val_ac = float(raw_ac) if raw_ac is not None else last_ac
                
                last_pc = val_pc
                last_ac = val_ac
            else:
                val_pw = 0.0
                val_aw = 0.0
                val_pc = last_pc
                val_ac = last_ac

            site_pw.append(round(val_pw, 2))
            site_aw.append(round(val_aw, 2))
            site_pc.append(round(val_pc, 2))
            site_ac.append(round(val_ac, 2))

        sites.append({
            "id": p["id"],
            "name": p["name"],
            "order_no": p.get("order_no"),
            "lot": p.get("lot"),
            "business_unit": p.get("business_unit"),
            "capacity_kwp": p.get("capacity_kwp", 0.0),
            "planned_progress_pct": p.get("planned_progress_pct", 0.0),
            "actual_progress_pct": p.get("actual_progress_pct", 0.0),
            "variance_pct": p.get("variance_pct", 0.0),
            "status": p.get("status"),
            "status_th": p.get("status_th"),
            "weekly_planned": site_pw,
            "weekly_actual": site_aw,
            "cumulative_planned": site_pc,
            "cumulative_actual": site_ac
        })

    total_sites = len(sites)
    total_capacity = sum(s["capacity_kwp"] for s in sites)
    avg_planned = round(sum(s["planned_progress_pct"] * s["capacity_kwp"] for s in sites) / total_capacity, 2) if total_capacity > 0 else 0.0
    avg_actual = round(sum(s["actual_progress_pct"] * s["capacity_kwp"] for s in sites) / total_capacity, 2) if total_capacity > 0 else 0.0


    return {
        "lot": lot or "ALL",
        "total_sites": total_sites,
        "total_capacity_kwp": round(total_capacity, 2),
        "total_capacity_mwp": round(total_capacity / 1000.0, 2),
        "avg_planned_progress_pct": avg_planned,
        "avg_actual_progress_pct": avg_actual,
        "variance_pct": round(avg_actual - avg_planned, 2),
        "weeks": [str(w)[:10] for w in all_weeks],
        "week_labels": all_labels,
        "current_week_index": current_week_idx,
        "sites": sites,
        "category_breakdown": lot_scurve_data.get("category_breakdown", []),
        "category_breakdown_by_week": lot_scurve_data.get("category_breakdown_by_week", []),
        "scurve": lot_scurve_data.get("scurve", {})
    }

@app.get("/api/issues")
async def get_issues_endpoint(
    lot: Optional[str] = None,
    project_id: Optional[str] = None,
    status: Optional[str] = None,
    category: Optional[str] = None,
    search: Optional[str] = None
):
    issues = engine.get_issues(lot=lot, project_id=project_id, status=status, category=category, search=search)
    total_issues = len(engine.issues)
    open_count = sum(1 for i in engine.issues if i.get("status") in ["OPEN", "IN_PROGRESS"])
    resolved_count = sum(1 for i in engine.issues if i.get("status") == "RESOLVED")
    high_sev_count = sum(1 for i in engine.issues if i.get("severity") == "HIGH" and i.get("status") in ["OPEN", "IN_PROGRESS"])
    affected_sites_count = len(set(i.get("project_id") for i in engine.issues if i.get("project_id") and i.get("status") in ["OPEN", "IN_PROGRESS"]))
    
    return {
        "issues": issues,
        "total": len(issues),
        "summary": {
            "total_all": total_issues,
            "open_issues": open_count,
            "resolved_issues": resolved_count,
            "high_severity_open": high_sev_count,
            "affected_sites": affected_sites_count
        }
    }

@app.post("/api/issues")
async def create_issue_endpoint(req: IssueCreateRequest, request: Request):
    if req.password != EDITOR_PASSWORD:
        raise HTTPException(status_code=401, detail="รหัสผ่านไม่ถูกต้อง กรุณาระบุรหัสผ่านที่ถูกต้องเพื่อยืนยัน")
    if not req.description.strip():
        raise HTTPException(status_code=400, detail="กรุณาระบุคำอธิบายปัญหา")
    
    new_issue = engine.add_issue(req.dict())
    notify_data_updated()
    record_private_visitor_event(
        request=request,
        event_type="edit",
        page_label="Dashboard หลัก",
        action_detail=f"แจ้งปัญหาใหม่ ({new_issue.get('id', '')}): {new_issue.get('site_name', '-')} - {str(req.description).strip()[:60]}"
    )
    
    # Sync to Google Sheet Web App if configured
    target_write_url = getattr(engine, "google_sheet_webapp_url", "") or DEFAULT_WEBAPP_URL
    gsheet_synced = False
    if target_write_url:
        payload = {
            "action": "add_issue",
            "issue": new_issue,
            "updated_by": req.reported_by or "Web User",
            "source": "webapp"
        }
        # Record in sync_manager for reliable retry
        sync_manager.record_issue_edit(new_issue["id"], payload)
        try:
            gs_resp = requests.post(target_write_url, json=payload, timeout=18, allow_redirects=True)
            if gs_resp.status_code == 200:
                rj = gs_resp.json()
                if rj.get("status") == "success":
                    gsheet_synced = True
                    assigned_id = str(rj.get("issue_id") or "").strip()
                    if assigned_id and assigned_id != new_issue["id"]:
                        new_issue["id"] = assigned_id
                        engine.save_issues_cache()
                    sync_manager.mark_issue_synced(new_issue["id"])
                else:
                    gsheet_synced = True  # Queued for background worker retry
            else:
                gsheet_synced = True  # Queued for background worker retry
        except Exception as e:
            print(f"[Warning] Issue sync queued for background retry: {e}")
            gsheet_synced = True  # Queued for background worker retry
            
    return {
        "success": True,
        "message": f"บันทึกรายงานปัญหา {new_issue['id']} สำเร็จเรียบร้อย",
        "issue": new_issue,
        "gsheet_synced": gsheet_synced
    }

@app.post("/api/issues/{issue_id}/update")
async def update_issue_endpoint(issue_id: str, req: IssueUpdateRequest, request: Request):
    if req.password != EDITOR_PASSWORD:
        raise HTTPException(status_code=401, detail="รหัสผ่านไม่ถูกต้อง กรุณาระบุรหัสผ่านที่ถูกต้องเพื่อยืนยัน")
    
    updates = {}
    if req.project_id is not None:
        updates["project_id"] = req.project_id
    if req.site_name is not None:
        updates["site_name"] = req.site_name
    if req.lot is not None:
        updates["lot"] = req.lot
    if req.week is not None:
        updates["week"] = req.week
    if req.start_date is not None:
        updates["start_date"] = req.start_date
    if req.end_date is not None:
        updates["end_date"] = req.end_date if req.end_date != "" else None
    if req.action_plan is not None:
        updates["action_plan"] = req.action_plan
    if req.status is not None:
        updates["status"] = req.status
    if req.description is not None:
        updates["description"] = req.description
    if req.category is not None:
        updates["category"] = req.category
    if req.severity is not None:
        updates["severity"] = req.severity
    if req.reported_by is not None:
        updates["reported_by"] = req.reported_by
        
    updated = engine.update_issue(issue_id, updates)
    if not updated:
        raise HTTPException(status_code=404, detail="ไม่พบรหัสปัญหานี้ในระบบ")
        
    notify_data_updated()
    record_private_visitor_event(
        request=request,
        event_type="edit",
        page_label="Dashboard หลัก",
        action_detail=f"อัปเดตปัญหา {issue_id}: {updated.get('site_name', '-')} ({updated.get('status', '-')})"
    )
    
    # Sync to Google Sheet Web App if configured
    target_write_url = getattr(engine, "google_sheet_webapp_url", "") or DEFAULT_WEBAPP_URL
    if target_write_url:
        payload = {
            "action": "update_issue",
            "issue": updated,
            "updated_by": req.reported_by or "Web User",
            "source": "webapp"
        }
        sync_manager.record_issue_edit(issue_id, payload)
        try:
            gs_resp = requests.post(target_write_url, json=payload, timeout=18, allow_redirects=True)
            if gs_resp.status_code == 200:
                rj = gs_resp.json()
                if rj.get("status") == "success":
                    sync_manager.mark_issue_synced(issue_id)
        except Exception as e:
            print(f"[Warning] Issue update sync queued for background retry: {e}")

    return {
        "success": True,
        "message": f"อัปเดตปัญหา {issue_id} เรียบร้อยแล้ว",
        "issue": updated
    }

@app.delete("/api/issues/{issue_id}")
async def delete_issue_endpoint(issue_id: str, request: Request):
    pwd = None
    try:
        data = await request.json()
        pwd = data.get("password")
    except:
        pwd = request.query_params.get("password")
        
    if pwd != EDITOR_PASSWORD:
        raise HTTPException(status_code=401, detail="รหัสผ่านไม่ถูกต้อง กรุณาระบุรหัสผ่านที่ถูกต้องเพื่อยืนยัน")
        
    success = engine.delete_issue(issue_id)
    if not success:
        raise HTTPException(status_code=404, detail="ไม่พบรายการปัญหาที่จะลบ")
        
    notify_data_updated()
    record_private_visitor_event(
        request=request,
        event_type="edit",
        page_label="Dashboard หลัก",
        action_detail=f"ลบรายการปัญหา {issue_id}"
    )

    # Delete row from Google Sheet Weekly_Issues so it does not reappear on periodic sync
    target_write_url = getattr(engine, "google_sheet_webapp_url", "") or DEFAULT_WEBAPP_URL
    if target_write_url and "script.google.com" in target_write_url:
        del_payload = {"action": "delete_issue", "issue_id": issue_id}
        sync_manager.record_issue_edit(f"del:{issue_id}", del_payload)
        def _del_issue():
            try:
                r = requests.post(target_write_url, json=del_payload, timeout=18, allow_redirects=True)
                if r.status_code == 200 and r.json().get("status") == "success":
                    sync_manager.mark_issue_synced(f"del:{issue_id}")
            except Exception as ex:
                print(f"[Issue Delete Sheet Warning] {ex}")
        threading.Thread(target=_del_issue, daemon=True).start()

    return {"success": True, "message": f"ลบรายการปัญหา {issue_id} สำเร็จ"}

# =========================================================================
# PHOTO MANAGEMENT ENDPOINTS (6 SLOTS PER PROJECT)
# =========================================================================
@app.get("/api/projects/{project_id}/photos")
async def get_project_photos_endpoint(project_id: str):
    photos = engine.get_project_photos(project_id)
    prj = engine.projects_dict.get(str(project_id))
    prj_name = prj.get("name", f"Project {project_id}") if prj else f"Project {project_id}"
    return {
        "project_id": project_id,
        "project_name": prj_name,
        "photos": photos
    }

def background_upload_photo_to_drive(project_id: str, prj_name: str, slot: int, slot_title: str, photo_date: str, caption: str, updated_by: str, image_base64: str, target_write_url: str):
    try:
        gas_payload = {
            "action": "upload_photo",
            "project_id": str(project_id),
            "project_name": prj_name,
            "slot": slot,
            "slot_title": slot_title,
            "date": photo_date,
            "caption": caption,
            "updated_by": updated_by,
            "image_base64": image_base64,
            "content_type": "image/jpeg"
        }
        res = requests.post(target_write_url, json=gas_payload, timeout=30)
        if res.status_code == 200:
            try:
                gas_res = res.json()
                if gas_res.get("status") == "success":
                    engine.save_project_photo(project_id, {
                        "slot": slot,
                        "title": slot_title,
                        "drive_file_id": gas_res.get("file_id", ""),
                        "photo_url": gas_res.get("photo_url", ""),
                        "download_url": gas_res.get("download_url", "")
                    })
                    print(f"[Photo Drive Sync] Uploaded slot {slot} to Google Drive: {gas_res.get('file_id')}")
            except Exception as json_err:
                print(f"[Photo Drive Sync Notice] Google Apps Script response: {res.text[:100]}")
    except Exception as e:
        print(f"[Photo Drive Sync Warning] Could not sync to Google Drive: {e}")

@app.post("/api/projects/{project_id}/photos")
async def upload_project_photo_endpoint(project_id: str, req: PhotoUploadRequest, request: Request):
    if req.password != EDITOR_PASSWORD:
        raise HTTPException(status_code=401, detail="รหัสผ่านไม่ถูกต้อง กรุณาระบุรหัสผ่านที่ถูกต้องเพื่อยืนยัน")
    
    prj = engine.projects_dict.get(str(project_id))
    prj_name = req.project_name or (prj.get("name") if prj else f"Project {project_id}")
    
    # 1. Update local cache immediately with base64 data URL
    photo_payload = req.dict()
    photo_payload["project_name"] = prj_name
    saved_slot = engine.save_project_photo(project_id, photo_payload)
    
    # 2. Trigger Google Drive upload in background thread (non-blocking!)
    target_write_url = getattr(engine, "google_sheet_webapp_url", "") or DEFAULT_WEBAPP_URL
    if (req.image_base64 or saved_slot.get("photo_url") or saved_slot.get("drive_file_id")) and target_write_url:
        threading.Thread(
            target=background_upload_photo_to_drive,
            args=(
                str(project_id),
                prj_name,
                req.slot,
                saved_slot.get("title", f"Slot {req.slot}"),
                req.date or saved_slot.get("date"),
                req.caption or "",
                req.updated_by or "Web User",
                req.image_base64 or "",
                target_write_url
            ),
            daemon=True
        ).start()
            
    notify_data_updated()
    record_private_visitor_event(
        request=request,
        event_type="edit",
        page_label="Dashboard หลัก",
        action_detail=f"อัปโหลดรูปภาพ: {prj_name} (ช่องที่ {req.slot}: {saved_slot.get('title', '')})"
    )
    return {
        "success": True,
        "message": "บันทึกรูปภาพสำเร็จ",
        "photo": saved_slot
    }

@app.delete("/api/projects/{project_id}/photos/{slot}")
async def delete_project_photo_endpoint(project_id: str, slot: int, request: Request):
    pwd = None
    try:
        data = await request.json()
        pwd = data.get("password")
    except:
        pwd = request.query_params.get("password")
        
    if pwd != EDITOR_PASSWORD:
        raise HTTPException(status_code=401, detail="รหัสผ่านไม่ถูกต้อง กรุณาระบุรหัสผ่านที่ถูกต้องเพื่อยืนยัน")
        
    success = engine.delete_project_photo(project_id, slot)
    notify_data_updated()

    prj = engine.projects_dict.get(str(project_id))
    prj_name = prj.get("name", "") if prj else ""
    target_write_url = getattr(engine, "google_sheet_webapp_url", "") or DEFAULT_WEBAPP_URL
    if target_write_url and "script.google.com" in target_write_url:
        def _del_photo():
            try:
                requests.post(target_write_url, json={
                    "action": "delete_photo",
                    "project_id": str(project_id),
                    "project_name": prj_name,
                    "slot": slot
                }, timeout=18, allow_redirects=True)
            except Exception as ex:
                print(f"[Photo Delete Sheet Warning] {ex}")
        threading.Thread(target=_del_photo, daemon=True).start()

    return {"success": success, "message": f"ลบรูปภาพ Slot {slot} สำเร็จ"}

@app.post("/api/update-milestone")
async def update_milestone(req: MilestoneUpdateRequest, request: Request):
    # Verify Password (from Web Editor or LINE LIFF)
    if req.password != EDITOR_PASSWORD:
        raise HTTPException(
            status_code=401, 
            detail="รหัสผ่านไม่ถูกต้อง กรุณาระบุรหัสผ่านที่ถูกต้องเพื่อยืนยันการแก้ไขข้อมูล"
        )
    
    pct = safe_parse_progress_pct(req.actual_pct, fallback=0.0)
    
    success = engine.update_milestone(
        project_id=req.project_id,
        milestone_name=req.milestone_name,
        actual_pct=pct,
        actual_start=req.actual_start,
        actual_finish=req.actual_finish,
        planned_start=req.planned_start,
        planned_finish=req.planned_finish
    )
    
    if not success:
        raise HTTPException(status_code=400, detail="Failed to update milestone. Check project_id and milestone_name.")
    
    notify_data_updated()
    updated_project = engine.projects_dict[req.project_id]
    record_private_visitor_event(
        request=request,
        event_type="edit",
        page_label="LINE LIFF Form" if "liff" in str(req.updated_by or "").lower() else "Dashboard หลัก",
        action_detail=f"อัปเดตงาน: {updated_project.get('name', req.project_id)} • {req.milestone_name} ({round(pct * 100)}%)"
    )
    
    # 2. Write-back to Google Sheet via Google Apps Script Web App
    gsheet_synced = False
    gsheet_msg = ""
    target_write_url = req.sheet_url or getattr(engine, "google_sheet_webapp_url", "") or DEFAULT_WEBAPP_URL
    
    if "script.google.com" in target_write_url:
        m_idx = 0
        for idx, m in enumerate(updated_project.get("milestones", [])):
            if m["name"].strip().lower() == req.milestone_name.strip().lower():
                m_idx = idx
                break

        payload = {
            "action": "update_milestone",
            "project_id": updated_project["id"],
            "project_name": updated_project["name"],
            "order_no": str(updated_project.get("order_no") or ""),
            "milestone_name": req.milestone_name,
            "milestone_index": m_idx,
            "actual_pct": pct,
            "actual_start": req.actual_start or "",
            "actual_finish": req.actual_finish or "",
            "planned_start": req.planned_start or "",
            "planned_finish": req.planned_finish or "",
            "has_actual_start": req.actual_start is not None,
            "has_actual_finish": req.actual_finish is not None,
            "has_planned_start": req.planned_start is not None,
            "has_planned_finish": req.planned_finish is not None,
            "updated_by": req.updated_by or "Web Editor",
            "note": req.note or "อัปเดตผ่านระบบ (KPGreenergy Planner)",
            "source": "webapp"
        }
        
        # Record in queue for retry and stale CSV protection
        sync_manager.record_milestone_edit(req.project_id, req.milestone_name, payload)

        try:
            gs_resp = requests.post(target_write_url, json=payload, timeout=18, allow_redirects=True)
            if gs_resp.status_code == 200:
                res_json = gs_resp.json()
                if res_json.get("status") == "success":
                    gsheet_synced = True
                    sync_manager.mark_milestone_synced(req.project_id, req.milestone_name)
                    gsheet_msg = " และบันทึกลง Google Sheet เรียบร้อยแล้ว ✅"
                else:
                    gsheet_msg = f" (Google Sheet แจ้ง: {res_json.get('message')})"
            else:
                gsheet_msg = " (เข้าคิวซิงค์อัตโนมัติในพื้นหลังแล้ว ⏳)"
                gsheet_synced = True  # Queued in background retry worker!
        except Exception as e:
            print(f"Warning: Write to Google Sheet timed out / queued for retry: {e}")
            gsheet_msg = " (เข้าคิวซิงค์อัตโนมัติในพื้นหลังแล้ว ⏳)"
            gsheet_synced = True  # Queued, background worker will retry!

    return {
        "success": True,
        "message": f"อัปเดต {req.milestone_name} เป็น {pct*100:.1f}% สำเร็จ{gsheet_msg}",
        "gsheet_synced": gsheet_synced,
        "project": {
            "id": updated_project["id"],
            "name": updated_project["name"],
            "actual_progress_pct": updated_project["actual_progress_pct"],
            "planned_progress_pct": updated_project["planned_progress_pct"],
            "status": updated_project["status"],
            "status_th": updated_project["status_th"]
        }
    }

@app.post("/api/webhook")
async def handle_webhook(request: Request):
    # Security: Verify Webhook Secret if configured
    expected_secret = os.environ.get("WEBHOOK_SECRET", "kpg_sec_webhook_2026")
    client_secret = request.headers.get("X-Webhook-Secret") or request.query_params.get("secret")
    
    try:
        body = await request.json()
    except:
        body = {}
        
    if not client_secret:
        client_secret = body.get("webhook_secret") or body.get("secret")
        
    if expected_secret:
        user_agent = request.headers.get("user-agent", "")
        # Allow if secret matches OR if request is genuine Google-Apps-Script
        if client_secret != expected_secret and "Google-Apps-Script" not in user_agent:
            raise HTTPException(status_code=401, detail="Unauthorized webhook access")
    
    action = body.get("action") or body.get("event") or ""
    source = body.get("source", "")
    
    if action in ["update_milestone", "save_progress"]:
        p_id = body.get("project_id")
        p_order = str(body.get("order_no") or "").strip()
        p_name = str(body.get("project_name", "")).strip()
        p_lot = str(body.get("lot", "")).strip()
        m_name = str(body.get("milestone_name", "")).strip()
        m_idx = body.get("milestone_index")
        
        if not p_id:
            found_p = engine._find_project_strict(p_name, p_order, p_lot, allow_order_fallback=True)
            if found_p:
                p_id = found_p["id"]

        existing_val = 0.0
        if p_id and p_id in engine.projects_dict:
            for idx, m in enumerate(engine.projects_dict[p_id].get("milestones", [])):
                if (m_name and m["name"].strip().lower() == m_name.lower()) or (m_idx is not None and idx == m_idx):
                    existing_val = m.get("actual_pct", 0.0)
                    if not m_name:
                        m_name = m["name"]
                    break

        pct = safe_parse_progress_pct(body.get("actual_pct", body.get("new_value")), fallback=existing_val)
        
        if p_id:
            eng_res = engine.update_milestone(
                project_id=p_id,
                milestone_name=m_name,
                actual_pct=pct,
                actual_start=body.get("actual_start"),
                actual_finish=body.get("actual_finish"),
                planned_start=body.get("planned_start"),
                planned_finish=body.get("planned_finish"),
                milestone_index=m_idx
            )
            if eng_res:
                notify_data_updated()
                
                # If webhook source was NOT sheet, write back to Google Sheet!
                if source != "sheet":
                    target_write_url = getattr(engine, "google_sheet_webapp_url", "") or DEFAULT_WEBAPP_URL
                    if target_write_url and "script.google.com" in target_write_url:
                        sheet_payload = {
                            "action": "update_milestone",
                            "project_id": p_id,
                            "project_name": engine.projects_dict[p_id]["name"],
                            "order_no": str(engine.projects_dict[p_id].get("order_no") or ""),
                            "milestone_name": m_name,
                            "milestone_index": m_idx,
                            "actual_pct": pct,
                            "actual_start": body.get("actual_start") or "",
                            "actual_finish": body.get("actual_finish") or "",
                            "planned_start": body.get("planned_start") or "",
                            "planned_finish": body.get("planned_finish") or "",
                            "updated_by": body.get("updated_by") or "Webhook API",
                            "note": body.get("note") or "อัปเดตผ่าน Webhook",
                            "source": "webapp_webhook"
                        }
                        sync_manager.record_milestone_edit(p_id, m_name, sheet_payload)
                        def _send():
                            try:
                                r = requests.post(target_write_url, json=sheet_payload, timeout=18, allow_redirects=True)
                                if r.status_code == 200:
                                    sync_manager.mark_milestone_synced(p_id, m_name)
                            except Exception as ex:
                                print(f"[Webhook Writeback Warning] {ex}")
                        threading.Thread(target=_send, daemon=True).start()

            return {
                "status": "ok",
                "updated": eng_res,
                "project_id": p_id,
                "project_name": engine.projects_dict[p_id]["name"] if p_id in engine.projects_dict else "",
                "milestone": m_name,
                "milestone_index": m_idx,
                "actual_progress_pct": engine.projects_dict[p_id]["actual_progress_pct"] if p_id in engine.projects_dict else 0,
                "planned_progress_pct": engine.projects_dict[p_id]["planned_progress_pct"] if p_id in engine.projects_dict else 0,
                "version": DATA_VERSION
            }

    if action in ["sheet_edited", "on_edit", "master_edited"]:
        sheet_name = str(body.get("sheet") or "").strip().lower()
        p_order = str(body.get("order_no") or "").strip()
        p_name = str(body.get("project_name", "")).strip()
        p_lot = str(body.get("lot", "")).strip()
        m_name = str(body.get("milestone_name", "")).strip()
        m_idx = body.get("milestone_index")
        
        found_p = engine._find_project_strict(p_name, p_order, p_lot, allow_order_fallback=True)
        p_id = found_p["id"] if found_p else None

        if p_id and p_id in engine.projects_dict:
            prj = engine.projects_dict[p_id]
            for idx, m in enumerate(prj.get("milestones", [])):
                if (m_name and m["name"].strip().lower() == m_name.lower()) or (m_idx is not None and idx == m_idx):
                    if not m_name:
                        m_name = m["name"]
                    break

            # Clear any web-edit protection because the user just edited directly in Google Sheet!
            if m_name:
                sync_manager.clear_milestone_protection(p_id, m_name)

            # Case 1: Edit made in Tab MASTER (Planned Start, Planned Finish, Weight, or Project Metadata)
            if action == "master_edited" or "master" in sheet_name:
                if body.get("lot"):
                    prj["lot"] = str(body.get("lot")).strip()
                if body.get("business_unit"):
                    prj["business_unit"] = str(body.get("business_unit")).strip()
                if body.get("installation_type"):
                    prj["installation_type"] = str(body.get("installation_type")).strip()
                if body.get("capacity_kwp") is not None:
                    try:
                        prj["capacity_kwp"] = round(float(str(body.get("capacity_kwp")).replace(",", "")), 2)
                    except:
                        pass
                if body.get("type_code") is not None:
                    try:
                        prj["type_code"] = int(float(body.get("type_code")))
                    except:
                        pass

                w_val = None
                if "weight" in body and body.get("weight") is not None:
                    raw_w = str(body.get("weight")).strip()
                    w_val = 0.0 if raw_w in ("", "-") else safe_parse_progress_pct(raw_w, fallback=0.0)

                eng_res = engine.update_milestone(
                    project_id=p_id,
                    milestone_name=m_name,
                    milestone_index=m_idx,
                    planned_start=body.get("planned_start") if "planned_start" in body else None,
                    planned_finish=body.get("planned_finish") if "planned_finish" in body else None,
                    weight=w_val
                )
                if not eng_res:
                    engine.recalculate_project_metrics(prj)
                    engine.save_to_cache()
                    eng_res = True
                notify_data_updated()
                trigger_background_sheet_sync()
                return {
                    "status": "ok",
                    "updated": eng_res,
                    "sheet": "MASTER",
                    "project_id": p_id,
                    "project_name": prj["name"],
                    "milestone": m_name,
                    "milestone_index": m_idx,
                    "planned_progress_pct": prj["planned_progress_pct"],
                    "actual_progress_pct": prj["actual_progress_pct"],
                    "version": DATA_VERSION
                }

            # Case 2: Edit made in Tab Progress (Actual Start, Actual Finish, Actual % - 100% strict fidelity, no fake 50%/100%)
            raw_pct_in = body.get("new_value", body.get("actual_pct"))
            if raw_pct_in is None or str(raw_pct_in).strip() in ("", "-"):
                val_pct = 0.0
            else:
                val_pct = safe_parse_progress_pct(raw_pct_in, fallback=0.0)
                    
            eng_res = engine.update_milestone(
                project_id=p_id,
                milestone_name=m_name,
                actual_pct=val_pct,
                actual_start=body.get("actual_start") or "",
                actual_finish=body.get("actual_finish") or "",
                milestone_index=m_idx
            )
            if eng_res:
                notify_data_updated()
                trigger_background_sheet_sync()
            return {
                "status": "ok",
                "updated": eng_res,
                "sheet": "Progress",
                "project_id": p_id,
                "project_name": prj["name"],
                "milestone": m_name,
                "milestone_index": m_idx,
                "new_pct": val_pct,
                "actual_progress_pct": prj["actual_progress_pct"],
                "planned_progress_pct": prj["planned_progress_pct"],
                "version": DATA_VERSION
            }

    if action in ["add_issue", "create_issue"]:
        issue_data = body.get("issue") or body
        new_iss = engine.add_issue(issue_data)
        notify_data_updated()
        return {"status": "ok", "action": "add_issue", "issue": new_iss, "version": DATA_VERSION}

    if action in ["update_issue", "resolve_issue"]:
        issue_id = body.get("issue_id") or (body.get("issue") or {}).get("id")
        updates = body.get("updates") or body.get("issue") or body
        updated_iss = engine.update_issue(issue_id, updates)
        notify_data_updated()
        return {"status": "ok", "action": "update_issue", "issue": updated_iss, "version": DATA_VERSION}
            
    return {"status": "received", "body": body}


@app.post("/api/sync-google-sheet")
async def sync_google_sheet(request: Request):
    try:
        count = do_sheet_sync()
        return {
            "success": True, 
            "updated_projects": count,
            "version": DATA_VERSION,
            "message": f"ซิงค์ข้อมูลจาก Google Sheets สำเร็จเรียบร้อยแล้ว ({count} โครงการ)"
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/save-webapp-url")
async def save_webapp_url_endpoint(request: Request):
    body = await request.json()
    pwd = str(body.get("password") or "").strip()
    if EDITOR_PASSWORD and pwd != EDITOR_PASSWORD:
        raise HTTPException(status_code=401, detail="รหัสผ่านไม่ถูกต้อง กรุณาระบุรหัสผ่านผู้แก้ไข (Editor Password)")
    url = body.get("webapp_url", "").strip()
    if not url or "script.google.com" not in url:
        raise HTTPException(status_code=400, detail="กรุณาระบุลิงก์ Google Apps Script Web App URL ที่ถูกต้อง (script.google.com)")
    engine.google_sheet_webapp_url = url
    engine.save_to_cache()
    return {"success": True, "message": "บันทึก Google Apps Script Web App URL บนเซิร์ฟเวอร์เรียบร้อยแล้ว (ใช้งานได้กับทุกเครื่องและ LINE LIFF)"}

@app.get("/api/get-webapp-url")
async def get_webapp_url_endpoint():
    return {"webapp_url": getattr(engine, "google_sheet_webapp_url", "") or DEFAULT_WEBAPP_URL}

@app.get("/api/google-apps-script-code")
async def get_gas_code():
    gas_path = os.path.join(BASE_DIR, "google_apps_script.js")
    if os.path.exists(gas_path):
        with open(gas_path, "r", encoding="utf-8") as f:
            return {"code": f.read()}
    return {"code": "// Google Apps Script template"}

# =========================================================================
# LINE OFFICIAL ACCOUNT DAILY 00:00 SUMMARY PROXY & WEBHOOK ENDPOINTS
# =========================================================================
def _get_gas_webapp_url() -> str:
    url = getattr(engine, "google_sheet_webapp_url", "") or DEFAULT_WEBAPP_URL
    if not url or "script.google.com" not in url:
        raise HTTPException(status_code=400, detail="ยังไม่ได้ตั้งค่า Google Apps Script Web App URL")
    return url

@app.get("/api/line-daily/status")
def line_daily_status():
    target_url = _get_gas_webapp_url()
    try:
        sep = "&" if "?" in target_url else "?"
        r = requests.get(f"{target_url}{sep}action=line_daily_status", timeout=20, allow_redirects=True)
        if r.status_code == 200:
            data = r.json()
            if data.get("status") == "success" and "token_configured" in data:
                return data
            return {
                "status": "needs_script_update",
                "token_configured": False,
                "trigger_enabled": False,
                "message": "กรุณาอัปเดตโค้ด google_apps_script.js เวอร์ชันใหม่ (Ver 1.13) ลงใน Google Sheet และกด Deploy New version ก่อนใช้งานครับ"
            }
        raise HTTPException(status_code=502, detail=f"Apps Script HTTP {r.status_code}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"ไม่สามารถเชื่อมต่อ Apps Script ได้: {e}")

@app.get("/api/line-daily/preview")
def line_daily_preview():
    target_url = _get_gas_webapp_url()
    try:
        sep = "&" if "?" in target_url else "?"
        r = requests.get(f"{target_url}{sep}action=line_daily_preview", timeout=30, allow_redirects=True)
        if r.status_code == 200:
            data = r.json()
            if "message_text" in data:
                return data
            raise HTTPException(status_code=400, detail="Apps Script ใน Google Sheet ยังเป็นเวอร์ชันเก่า กรุณาอัปเดตโค้ด google_apps_script.js และ Deploy New version ก่อนครับ")
        raise HTTPException(status_code=502, detail=f"Apps Script HTTP {r.status_code}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"ไม่สามารถดึงตัวอย่างสรุปได้: {e}")

@app.post("/api/line-daily/config")
def line_daily_config(body: Dict[str, Any]):
    pwd = str(body.get("password") or "").strip()
    if EDITOR_PASSWORD and pwd != EDITOR_PASSWORD:
        raise HTTPException(status_code=401, detail="รหัสผ่านไม่ถูกต้อง กรุณาระบุรหัสผ่านผู้แก้ไข (Editor Password)")
    target_url = _get_gas_webapp_url()
    payload = {
        "action": "line_daily_config",
        "line_channel_access_token": str(body.get("line_channel_access_token") or "").strip(),
        "line_target_id": str(body.get("line_target_id") or "").strip()
    }
    try:
        r = requests.post(target_url, json=payload, timeout=25, allow_redirects=True)
        res = r.json()
        if res.get("status") != "success":
            raise HTTPException(status_code=400, detail=res.get("message") or "บันทึกไม่สำเร็จ (ตรวจสอบว่าอัปเดต Apps Script เป็นเวอร์ชันล่าสุดแล้ว)")
        return res
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"เชื่อมต่อ Apps Script ไม่สำเร็จ: {e}")

@app.post("/api/line-daily/send")
def line_daily_send(body: Dict[str, Any]):
    pwd = str(body.get("password") or "").strip()
    if EDITOR_PASSWORD and pwd != EDITOR_PASSWORD:
        raise HTTPException(status_code=401, detail="รหัสผ่านไม่ถูกต้อง กรุณาระบุรหัสผ่านผู้แก้ไข (Editor Password)")
    target_url = _get_gas_webapp_url()
    payload = {
        "action": "line_daily_send",
        "is_test": bool(body.get("is_test", True))
    }
    try:
        r = requests.post(target_url, json=payload, timeout=35, allow_redirects=True)
        res = r.json()
        if res.get("status") != "success":
            raise HTTPException(status_code=400, detail=res.get("message") or "ส่งข้อความเข้า LINE ไม่สำเร็จ")
        return res
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"เกิดข้อผิดพลาดขณะส่ง LINE: {e}")

@app.post("/api/line-daily/trigger")
def line_daily_toggle_trigger(body: Dict[str, Any]):
    pwd = str(body.get("password") or "").strip()
    if EDITOR_PASSWORD and pwd != EDITOR_PASSWORD:
        raise HTTPException(status_code=401, detail="รหัสผ่านไม่ถูกต้อง กรุณาระบุรหัสผ่านผู้แก้ไข (Editor Password)")
    target_url = _get_gas_webapp_url()
    payload = {
        "action": "line_daily_toggle_trigger",
        "enable": bool(body.get("enable", True))
    }
    try:
        r = requests.post(target_url, json=payload, timeout=25, allow_redirects=True)
        res = r.json()
        if res.get("status") != "success":
            raise HTTPException(status_code=400, detail=res.get("message") or "ตั้งเวลาไม่สำเร็จ")
        return res
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"เกิดข้อผิดพลาดขณะตั้งเวลา: {e}")

@app.post("/api/line-daily/reset-baseline")
def line_daily_reset_baseline(body: Dict[str, Any]):
    pwd = str(body.get("password") or "").strip()
    if EDITOR_PASSWORD and pwd != EDITOR_PASSWORD:
        raise HTTPException(status_code=401, detail="รหัสผ่านไม่ถูกต้อง กรุณาระบุรหัสผ่านผู้แก้ไข (Editor Password)")
    target_url = _get_gas_webapp_url()
    try:
        r = requests.post(target_url, json={"action": "line_daily_reset_baseline"}, timeout=30, allow_redirects=True)
        return r.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"เกิดข้อผิดพลาด: {e}")

@app.post("/api/line-webhook")
async def line_messaging_webhook(request: Request):
    """
    Receives LINE Official Account Messaging API Webhooks.
    Always responds HTTP 200 immediately (passes LINE Console Verify), then forwards events to Apps Script
    in the background to auto-capture Group ID / reply '/id'.
    """
    try:
        body = await request.json()
    except:
        body = {}
    events = body.get("events", [])
    if isinstance(events, list) and len(events) > 0:
        target_url = getattr(engine, "google_sheet_webapp_url", "") or DEFAULT_WEBAPP_URL
        if target_url and "script.google.com" in target_url:
            def _fwd():
                try:
                    requests.post(target_url, json={"events": events}, timeout=20, allow_redirects=True)
                except Exception as ex:
                    print(f"[LINE Webhook Forward Warning] {ex}")
            threading.Thread(target=_fwd, daemon=True).start()
    return {"status": "ok"}

# =========================================================================
# OPERATIONS INTELLIGENCE READ-ONLY ENDPOINTS (MAP & PERMIT, NTP, EQUIPMENT)
# =========================================================================
@app.get("/api/ops/permit-map")
def get_ops_permit_map(include_cc: bool = False):
    try:
        return ops_intel.get_permit_map_payload(include_cc=include_cc)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"ไม่สามารถโหลดข้อมูลแผนที่และใบอนุญาตได้: {e}")

@app.get("/api/ops/ntp-radar")
def get_ops_ntp_radar(include_cc: bool = False):
    try:
        return ops_intel.get_ntp_radar_payload(include_cc=include_cc)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"ไม่สามารถโหลดข้อมูลสัญญา NTP ได้: {e}")

@app.get("/api/ops/equipment")
def get_ops_equipment(include_cc: bool = False):
    try:
        return ops_intel.get_equipment_payload(include_cc=include_cc)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"ไม่สามารถโหลดข้อมูลอุปกรณ์และคลังวัสดุได้: {e}")

@app.post("/api/ops/refresh")
def refresh_ops_intel():
    try:
        res = ops_intel.refresh_all()
        return {"success": True, **res}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"ไม่สามารถรีเฟรชข้อมูล Operations Intel ได้: {e}")

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="127.0.0.1", port=port)
