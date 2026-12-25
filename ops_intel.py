import os
import re
import csv
import io
import json
import time
import threading
import requests
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, date
from typing import Dict, List, Any, Optional, Tuple

from engine import DEFAULT_SHEET_ID, bkk_now, bkk_today

OPS_CACHE_PATH = os.path.join(os.path.dirname(__file__), "ops_intel_cache.json")
OPS_CACHE_TTL_SEC = 600  # 10 minutes auto-refresh TTL

# Verified 100% Read-Only CSV GIDs on Production Google Sheet (1aPUK_Lpe2629DxU1fVGdcrE5IqTvnNXbU-ejaYRIrqU)
GID_PERMIT = os.environ.get("GID_PERMIT", "73451020")
GID_NTP = os.environ.get("GID_NTP", "564094136")
GID_EQUIPMENT = os.environ.get("GID_EQUIPMENT", "58716531")
GID_CARPORT = os.environ.get("GID_CARPORT", "3748106")
GID_PANEL_STOCK = os.environ.get("GID_PANEL_STOCK", "1911150889")
GID_INV_HOUSE = os.environ.get("GID_INV_HOUSE", "1805174430")

_ERROR_TOKENS = {"#N/A", "#REF!", "#VALUE!", "#DIV/0!", "#NAME?", "#ERROR!", "N/A", "NONE", "NULL", "-"}


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s.upper() in _ERROR_TOKENS:
        return ""
    return s


def _safe_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    s = _clean_str(val)
    if not s:
        return default
    s = s.replace(",", "").replace("%", "").replace("฿", "").strip()
    try:
        return float(s)
    except (ValueError, TypeError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    f = _safe_float(val, None)
    return int(round(f)) if f is not None else default


def _norm_key(s: str) -> str:
    return re.sub(r"\s+", "", str(s or "").strip().lower())


def _is_cc_lot(lot: str) -> bool:
    u = str(lot or "").strip().upper()
    return "CC" in u or "ยกเลิก" in u


def _parse_flexible_date(val: Any) -> Optional[date]:
    s = _clean_str(val)
    if not s:
        return None
    # Strip time portion if present
    s = s.split(" ")[0].strip()

    # ISO YYYY-MM-DD
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y > 2400:
            y -= 543
        try:
            return date(y, mo, d)
        except ValueError:
            return None

    # DD/MM/YYYY or DD-MM-YYYY or DD/MM/YY
    m = re.match(r"^(\d{1,2})[\/\-](\d{1,2})[\/\-](\d{2,4})$", s)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        if y > 2400:
            y -= 543
        if 2020 <= y <= 2035:
            try:
                return date(y, mo, d)
            except ValueError:
                return None

    return None


def _classify_permit_status(text: str) -> str:
    """Classifies Thai/English free-text permit status into APPROVED / SUBMITTED / ISSUE / PENDING."""
    t = _clean_str(text)
    if not t:
        return "PENDING"
    tl = t.lower()
    if any(k in tl for k in ("ได้รับแล้ว", "ได้รับใบอนุญาต", "ได้รับอนุญาต", "done", "approved", "ผ่าน", "เสร็จ", "เรียบร้อย", "ขนานไฟแล้ว", "จ่ายไฟแล้ว", "มีวิศวกรเซ็นแล้ว", "เซ็นแล้ว", "ได้รับแบบคืนแล้ว", "ได้รับเอกสารแล้ว")):
        return "APPROVED"
    if any(k in tl for k in ("แก้ไข", "ตีกลับ", "ติดปัญหา", "รอแก้", "ไม่ผ่าน", "ปฏิเสธ")):
        return "ISSUE"
    if any(k in tl for k in ("ยื่น", "เลขลงรับ", "กำลัง", "อยู่ระหว่าง", "เตรียม", "แพลน", "ส่ง", "นัด", "รอพิจารณา", "รอตรวจ", "ตรวจ")):
        return "SUBMITTED"
    return "SUBMITTED"


def _classify_onsite_status(onsite_val: str, spec_vals: List[str]) -> Tuple[str, str]:
    """
    Determines equipment category status:
      - 'ONSITE'  : Date or positive confirmation present in onsite/status column
      - 'PENDING' : Equipment has non-empty/non-zero spec requirement, but not yet onsite
      - 'NA'      : Not applicable for this site
    Returns (status_code, display_note)
    """
    ov = _clean_str(onsite_val)
    if ov:
        ovl = ov.lower()
        if any(k in ovl for k in ("รอ", "ยังไม่", "ค้าง", "สั่ง", "ผลิต", "pending")):
            return "PENDING", ov
        return "ONSITE", ov

    # Check if site actually requires this equipment category
    has_req = False
    for sv in spec_vals:
        c = _clean_str(sv)
        if not c:
            continue
        f = _safe_float(c, None)
        if f is not None:
            if f > 0:
                has_req = True
                break
        else:
            if c.lower() not in ("no", "none", "0", "0.0", "ไม่ใช้", "ไม่มี"):
                has_req = True
                break

    if has_req:
        return "PENDING", "รอจัดส่งเข้าหน้างาน"
    return "NA", "-"


class OperationsIntelEngine:
    """
    100% Read-Only Operations Intelligence Engine reading 6 supplementary tabs from Production Google Sheet:
      1. Check list Permit (GPS Map + Permit Pipeline + PVsyst + Contacts + AMR)
      2. NTP (Contract Expiry & Overdue Radar)
      3. อุปกรณ์ + Carport Standard Lot2,3 + Site list 5.4 + INVERTER HOUSE 175 LOT2(AT)
    Never writes to or modifies any Google Sheet tab.
    """

    def __init__(self, project_engine, sheet_id: str = DEFAULT_SHEET_ID):
        self.engine = project_engine
        self.sheet_id = sheet_id or DEFAULT_SHEET_ID
        self.lock = threading.Lock()
        self.last_sync_ts: float = 0.0
        self.last_sync_str: str = "-"
        self.is_syncing: bool = False
        self.data: Dict[str, Any] = {
            "permit_rows": [],
            "ntp_rows": [],
            "equipment_rows": [],
            "carport_rows": [],
            "panel_stock": {"summary": {}, "transfers": [], "allocations": []},
            "inv_house_rows": [],
            "synced_at": "-"
        }
        self._load_cache()

    def _load_cache(self):
        if os.path.exists(OPS_CACHE_PATH):
            try:
                with open(OPS_CACHE_PATH, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if isinstance(cached, dict) and "permit_rows" in cached:
                    self.data = cached
                    self.last_sync_str = cached.get("synced_at", "-")
                    self.last_sync_ts = float(cached.get("synced_ts", 0.0) or 0.0)
            except Exception as e:
                print(f"[OpsIntel Cache Warning] {e}")

    def _save_cache(self):
        try:
            payload = dict(self.data)
            payload["synced_at"] = self.last_sync_str
            payload["synced_ts"] = self.last_sync_ts
            tmp_path = OPS_CACHE_PATH + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp_path, OPS_CACHE_PATH)
        except Exception as e:
            print(f"[OpsIntel Cache Save Warning] {e}")

    def _fetch_csv(self, gid: str) -> List[List[str]]:
        url = f"https://docs.google.com/spreadsheets/d/{self.sheet_id}/export?format=csv&gid={gid}"
        resp = requests.get(url, timeout=25, allow_redirects=True)
        resp.raise_for_status()
        ct = (resp.headers.get("content-type") or "").lower()
        if "text/csv" not in ct and "text/plain" not in ct and "application/octet-stream" not in ct:
            raise ValueError(f"Unexpected content-type for gid={gid}: {ct}")
        text = resp.content.decode("utf-8-sig", errors="replace")
        return list(csv.reader(io.StringIO(text)))

    def _build_project_lookup(self) -> Tuple[Dict[str, Dict], Dict[str, Dict], Dict[str, Dict]]:
        by_norm_name: Dict[str, Dict] = {}
        by_order: Dict[str, Dict] = {}
        all_prjs = getattr(self.engine, "all_projects", None) or getattr(self.engine, "projects", []) or []
        energized_ids = set()
        try:
            esum = self.engine.get_energized_summary()
            for sid in esum.get("site_ids", []):
                if sid:
                    energized_ids.add(str(sid))
        except Exception:
            pass

        by_id: Dict[str, Dict] = {}
        for p in all_prjs:
            pid = str(p.get("id") or "")
            info = {
                "id": pid,
                "name": p.get("name", ""),
                "order_no": str(p.get("order_no") or "").strip(),
                "lot": p.get("lot", ""),
                "business_unit": p.get("business_unit", ""),
                "capacity_kwp": float(p.get("capacity_kwp") or 0.0),
                "installation_type": p.get("installation_type", ""),
                "actual_progress_pct": float(p.get("actual_progress_pct") or 0.0),
                "planned_progress_pct": float(p.get("planned_progress_pct") or 0.0),
                "variance_pct": float(p.get("variance_pct") or 0.0),
                "status": p.get("status", "ON_TRACK"),
                "status_th": p.get("status_th", "ตามแผนงาน"),
                "is_energized": (pid in energized_ids) or (float(p.get("actual_progress_pct") or 0.0) >= 99.5),
                "is_cc": _is_cc_lot(p.get("lot", ""))
            }
            by_id[pid] = info
            nk = _norm_key(info["name"])
            if nk:
                by_norm_name[nk] = info
            # Normalized integer order_no
            ord_clean = info["order_no"].replace(".0", "").strip()
            if ord_clean and ord_clean.isdigit():
                # Prefer non-CC if duplicate order_no exists
                if ord_clean not in by_order or (by_order[ord_clean]["is_cc"] and not info["is_cc"]):
                    by_order[ord_clean] = info
        return by_norm_name, by_order, by_id

    def _match_project(self, name: str, order_no: str, by_norm: Dict[str, Dict], by_order: Dict[str, Dict]) -> Optional[Dict]:
        nk = _norm_key(name)
        if nk and nk in by_norm:
            return by_norm[nk]
        # Partial match for minor Thai spelling/prefix differences (length >= 6)
        if nk and len(nk) >= 6:
            for k, v in by_norm.items():
                if len(k) >= 6 and (nk in k or k in nk):
                    return v
        ord_clean = _clean_str(order_no).replace(".0", "").strip()
        if ord_clean and ord_clean in by_order:
            return by_order[ord_clean]
        return None

    def _cell(self, row: List[str], idx: int) -> str:
        return row[idx].strip() if idx < len(row) else ""

    def _parse_permit(self, rows: List[List[str]], by_norm: Dict, by_order: Dict) -> List[Dict[str, Any]]:
        results = []
        # Data starts at index 4 (Row 5 in Google Sheet)
        for ri in range(4, len(rows)):
            r = rows[ri]
            name = _clean_str(self._cell(r, 3))
            if not name or name.isdigit():
                continue
            order_no = _clean_str(self._cell(r, 2)).replace(".0", "")
            matched = self._match_project(name, order_no, by_norm, by_order)

            lot_raw = _clean_str(self._cell(r, 5))
            lot = matched["lot"] if matched and matched.get("lot") else (lot_raw or "-")
            is_cc = matched["is_cc"] if matched else _is_cc_lot(lot)

            gps_raw = _clean_str(self._cell(r, 10))
            lat, lng = None, None
            gm = re.match(r"^(-?\d+\.\d+)\s*,\s*(-?\d+\.\d+)$", gps_raw)
            if gm:
                lat_v, lng_v = float(gm.group(1)), float(gm.group(2))
                # Sanity bounds around Thailand (5..21 N, 97..106 E)
                if 4.0 <= lat_v <= 22.0 and 96.0 <= lng_v <= 107.0:
                    lat, lng = round(lat_v, 6), round(lng_v, 6)

            dc_kwp = _safe_float(self._cell(r, 7), None)
            if dc_kwp is None and matched:
                dc_kwp = matched["capacity_kwp"]
            ac_kw = _safe_float(self._cell(r, 8), None)

            # Permit steps (exact 0-based indices verified from CSV)
            deed_text = _clean_str(self._cell(r, 27)) or _clean_str(self._cell(r, 23))
            land_use_text = _clean_str(self._cell(r, 39)) or _clean_str(self._cell(r, 40)) or _clean_str(self._cell(r, 38))
            drawing_text = _clean_str(self._cell(r, 45)) or _clean_str(self._cell(r, 44))
            o1_text = _clean_str(self._cell(r, 48)) or _clean_str(self._cell(r, 46)) or _clean_str(self._cell(r, 47))
            o1_detail = _clean_str(self._cell(r, 46))
            rorngor4_text = _clean_str(self._cell(r, 54))
            porkor2_text = _clean_str(self._cell(r, 57))
            parallel_text = _clean_str(self._cell(r, 62))
            erc_text = _clean_str(self._cell(r, 65))

            permits = {
                "deed": {"status": _classify_permit_status(deed_text), "text": deed_text or "-"},
                "land_use": {"status": _classify_permit_status(land_use_text), "text": land_use_text or "-"},
                "drawing": {"status": _classify_permit_status(drawing_text), "text": drawing_text or "-"},
                "o1": {"status": _classify_permit_status(o1_text), "text": o1_text or "-", "detail": o1_detail or ""},
                "rorngor4": {"status": _classify_permit_status(rorngor4_text), "text": rorngor4_text or "-"},
                "porkor2": {"status": _classify_permit_status(porkor2_text), "text": porkor2_text or "-"},
                "parallel": {"status": _classify_permit_status(parallel_text), "text": parallel_text or "-"},
                "erc": {"status": _classify_permit_status(erc_text), "text": erc_text or "-"},
            }

            results.append({
                "row_no": ri + 1,
                "project_id": matched["id"] if matched else "",
                "order_no": order_no or (matched["order_no"] if matched else ""),
                "name": matched["name"] if matched else name,
                "sheet_name": name,
                "investor": _clean_str(self._cell(r, 0)) or "-",
                "farm_type": _clean_str(self._cell(r, 1)) or "-",
                "company": _clean_str(self._cell(r, 4)) or "-",
                "lot": lot,
                "business_unit": _clean_str(self._cell(r, 6)) or (matched["business_unit"] if matched else "-"),
                "dc_kwp": round(dc_kwp, 2) if dc_kwp is not None else 0.0,
                "ac_kw": round(ac_kw, 2) if ac_kw is not None else 0.0,
                "installation_type": _clean_str(self._cell(r, 9)) or (matched["installation_type"] if matched else "-"),
                "lat": lat,
                "lng": lng,
                "gps_raw": gps_raw,
                "address": _clean_str(self._cell(r, 12)) or "-",
                "contact_name": _clean_str(self._cell(r, 13)) or "-",
                "contact_phone": _clean_str(self._cell(r, 14)) or "-",
                "amr_user": _clean_str(self._cell(r, 15)) or "",
                "amr_pass": _clean_str(self._cell(r, 16)) or "",
                "pvsyst_dc_kw": _safe_float(self._cell(r, 17), None),
                "pvsyst_pr": _safe_float(self._cell(r, 18), None),
                "pvsyst_yield": _safe_float(self._cell(r, 19), None),
                "pvsyst_curtailment_pct": _safe_float(self._cell(r, 21), None),
                "province": _clean_str(self._cell(r, 28)) or "-",
                "region": _clean_str(self._cell(r, 29)) or "-",
                "zoning": _clean_str(self._cell(r, 30)) or "-",
                "contractor": _clean_str(self._cell(r, 41)) or _clean_str(self._cell(r, 42)) or "-",
                "engineer_owner": _clean_str(self._cell(r, 43)) or "-",
                "o1_plan_date": _clean_str(self._cell(r, 49)) or "-",
                "o1_actual_date": _clean_str(self._cell(r, 50)) or "-",
                "permits": permits,
                "actual_progress_pct": matched["actual_progress_pct"] if matched else 0.0,
                "planned_progress_pct": matched["planned_progress_pct"] if matched else 0.0,
                "project_status": matched["status"] if matched else "UNKNOWN",
                "project_status_th": matched["status_th"] if matched else "-",
                "is_energized": matched["is_energized"] if matched else False,
                "is_cc": is_cc
            })
        return results

    def _parse_ntp(self, rows: List[List[str]], by_norm: Dict, by_order: Dict) -> List[Dict[str, Any]]:
        results = []
        today = bkk_today()
        # Data starts at index 3 (Row 4 in Google Sheet)
        for ri in range(3, len(rows)):
            r = rows[ri]
            site_name = _clean_str(self._cell(r, 1))
            if not site_name or site_name.isdigit():
                continue
            order_no = _clean_str(self._cell(r, 0)).replace(".0", "")
            matched = self._match_project(site_name, order_no, by_norm, by_order)

            lot_raw = _clean_str(self._cell(r, 2))
            lot = matched["lot"] if matched and matched.get("lot") else (lot_raw or "-")
            is_cc = matched["is_cc"] if matched else _is_cc_lot(lot)

            cap = _safe_float(self._cell(r, 3), None)
            if cap is None and matched:
                cap = matched["capacity_kwp"]

            sign_date_raw = _clean_str(self._cell(r, 4))
            sign_date_obj = _parse_flexible_date(sign_date_raw)
            duration_days = _safe_int(self._cell(r, 5), 0)
            expire_raw = _clean_str(self._cell(r, 6))
            expire_obj = _parse_flexible_date(expire_raw)
            sign_status = _clean_str(self._cell(r, 7))
            sheet_expire_status = _clean_str(self._cell(r, 8))
            notes = _clean_str(self._cell(r, 9))

            days_remaining = (expire_obj - today).days if expire_obj else None
            is_energized = matched["is_energized"] if matched else False
            act_pct = matched["actual_progress_pct"] if matched else 0.0
            plan_pct = matched["planned_progress_pct"] if matched else 0.0

            # Smart executive status classification
            if is_energized:
                ntp_state = "COMPLETED_ENERGIZED"
                ntp_state_th = "จ่ายไฟ/เสร็จสิ้นแล้ว"
            elif not sign_date_obj and not expire_obj and not sign_status:
                ntp_state = "UNSIGNED"
                ntp_state_th = "ยังไม่เซ็น NTP"
            elif (days_remaining is not None and days_remaining < 0) or sheet_expire_status.lower() == "expired":
                ntp_state = "EXPIRED_ACTIVE"
                ntp_state_th = "หมดอายุ (ยังไม่เสร็จ)"
            elif days_remaining is not None and days_remaining <= 30:
                ntp_state = "EXPIRING_SOON"
                ntp_state_th = "ใกล้หมดอายุ (≤30 วัน)"
            else:
                ntp_state = "ACTIVE_ON_TIME"
                ntp_state_th = "อยู่ในสัญญา NTP"

            results.append({
                "row_no": ri + 1,
                "project_id": matched["id"] if matched else "",
                "order_no": order_no or (matched["order_no"] if matched else ""),
                "name": matched["name"] if matched else site_name,
                "lot": lot,
                "capacity_kwp": round(cap, 2) if cap is not None else 0.0,
                "sign_date": sign_date_obj.strftime("%Y-%m-%d") if sign_date_obj else (sign_date_raw or "-"),
                "duration_days": duration_days,
                "expire_date": expire_obj.strftime("%Y-%m-%d") if expire_obj else (expire_raw or "-"),
                "sign_flag": sign_status or "-",
                "sheet_expire_status": sheet_expire_status or "-",
                "days_remaining": days_remaining,
                "ntp_state": ntp_state,
                "ntp_state_th": ntp_state_th,
                "notes": notes,
                "actual_progress_pct": act_pct,
                "planned_progress_pct": plan_pct,
                "is_energized": is_energized,
                "is_cc": is_cc
            })

        # Sort urgent EXPIRED_ACTIVE (lowest progress / most overdue first), then EXPIRING_SOON, UNSIGNED, ACTIVE, COMPLETED
        prio = {"EXPIRED_ACTIVE": 0, "EXPIRING_SOON": 1, "UNSIGNED": 2, "ACTIVE_ON_TIME": 3, "COMPLETED_ENERGIZED": 4}
        results.sort(key=lambda x: (prio.get(x["ntp_state"], 9), x["actual_progress_pct"], x["days_remaining"] if x["days_remaining"] is not None else 9999))
        return results

    def _parse_equipment(self, rows: List[List[str]], by_norm: Dict, by_order: Dict) -> List[Dict[str, Any]]:
        results = []
        # Data starts at index 5 (Row 6 in Google Sheet)
        for ri in range(5, len(rows)):
            r = rows[ri]
            site_name = _clean_str(self._cell(r, 4))
            if not site_name or site_name.isdigit():
                continue
            matched = self._match_project(site_name, "", by_norm, by_order)
            lot_raw = _clean_str(self._cell(r, 3))
            lot = matched["lot"] if matched and matched.get("lot") else (lot_raw or "-")
            is_cc = matched["is_cc"] if matched else _is_cc_lot(lot)

            cap = _safe_float(self._cell(r, 6), None)
            if cap is None and matched:
                cap = matched["capacity_kwp"]

            # 10 Equipment Readiness Categories (exact verified 0-based indices)
            # Cross-checked against Progress milestones so installed items (>0%) are recognized as already onsite
            # even when nobody filled in the delivery date on the อุปกรณ์ tab!
            eq_to_progress_ms = {
                "inv_house": [13, 14],   # 0.Inverter Station / 1.MDB&INVERTER Shelf
                "mounting": [16],        # 3.Mounting structure installation
                "pv": [18],              # 5.PV module installation
                "rsd": [18, 31],         # 5.PV module installation / Testing & Commissioning
                "inverter": [19],        # 6.Inverter Installation
                "dc_cable": [23],        # 10.Cabling & Termination PV to Inverters
                "sensor": [25],          # 12.Weather Station Installation
                "ee_panel": [20],        # 7.Electrical Panel Installation
                "transformer": [27],     # 14.Transformer Installation and Tie in
                "ctpt": [28],            # 15.Protection Relay Panel & CT PT MV/LV
            }

            prj_full = None
            if matched and matched.get("id"):
                prj_full = getattr(self.engine, "projects_dict", {}).get(str(matched["id"]))
            prj_milestones = (prj_full.get("milestones", []) if isinstance(prj_full, dict) else []) or []

            specs_and_status = [
                ("inv_house", "Inverter House", self._cell(r, 11), [self._cell(r, 9), self._cell(r, 10)]),
                ("mounting", "Mounting", self._cell(r, 17), [self._cell(r, 12), self._cell(r, 13), self._cell(r, 14), self._cell(r, 15), self._cell(r, 16)]),
                ("pv", "PV Panel", self._cell(r, 21), [self._cell(r, 18), self._cell(r, 19), self._cell(r, 20)]),
                ("rsd", "RSD", self._cell(r, 24), [self._cell(r, 22), self._cell(r, 23)]),
                ("inverter", "Inverter", self._cell(r, 28), [self._cell(r, 25), self._cell(r, 26), self._cell(r, 27)]),
                ("dc_cable", "สาย DC", self._cell(r, 31), [self._cell(r, 29), self._cell(r, 30), self._cell(r, 50), self._cell(r, 51)]),
                ("sensor", "Sensor", self._cell(r, 35), [self._cell(r, 32), self._cell(r, 33), self._cell(r, 34)]),
                ("ee_panel", "EE Panel", self._cell(r, 41) or self._cell(r, 42), [self._cell(r, 36), self._cell(r, 37), self._cell(r, 38), self._cell(r, 39), self._cell(r, 40)]),
                ("transformer", "Transformer", self._cell(r, 45), [self._cell(r, 43), self._cell(r, 44)]),
                ("ctpt", "MV CTPT", self._cell(r, 47), [self._cell(r, 46)]),
            ]

            categories = {}
            req_cnt = 0
            onsite_cnt = 0
            inferred_cnt = 0
            missing_labels = []
            unclaimed_labels = []
            for key, label, onsite_val, spec_list in specs_and_status:
                st, note = _classify_onsite_status(onsite_val, spec_list)
                ms_pct_max = 0.0
                ms_matched_name = ""
                if st == "PENDING" and prj_milestones:
                    for mi in eq_to_progress_ms.get(key, []):
                        if mi < len(prj_milestones):
                            mp = float(prj_milestones[mi].get("actual_pct") or 0.0)
                            if mp > ms_pct_max:
                                ms_pct_max = mp
                                ms_matched_name = prj_milestones[mi].get("name", "")
                    if ms_pct_max > 0:
                        st = "INFERRED_ONSITE"
                        pct_disp = int(round(ms_pct_max * 100))
                        note = f"อ้างอิงจาก Progress: {ms_matched_name} {pct_disp}% (ยังไม่ลงวันที่ในแท็บอุปกรณ์)"

                categories[key] = {"status": st, "note": note, "label": label, "progress_pct": int(round(ms_pct_max * 100))}
                if st != "NA":
                    req_cnt += 1
                    if st == "ONSITE":
                        onsite_cnt += 1
                    elif st == "INFERRED_ONSITE":
                        onsite_cnt += 1
                        inferred_cnt += 1
                        unclaimed_labels.append(label)
                    else:
                        missing_labels.append(label)

            readiness_pct = round((onsite_cnt / req_cnt) * 100, 1) if req_cnt > 0 else 100.0

            pv_qty = _safe_int(self._cell(r, 18)) + _safe_int(self._cell(r, 19)) + _safe_int(self._cell(r, 20))
            inv_50 = _safe_int(self._cell(r, 25))
            inv_125 = _safe_int(self._cell(r, 26))

            results.append({
                "row_no": ri + 1,
                "project_id": matched["id"] if matched else "",
                "name": matched["name"] if matched else site_name,
                "business_unit": _clean_str(self._cell(r, 0)) or (matched["business_unit"] if matched else "-"),
                "start_month": _clean_str(self._cell(r, 1)) or "-",
                "lot": lot,
                "installation_type": _clean_str(self._cell(r, 5)) or (matched["installation_type"] if matched else "-"),
                "capacity_kwp": round(cap, 2) if cap is not None else 0.0,
                "contractor": _clean_str(self._cell(r, 7)) or "-",
                "contractor_status": _clean_str(self._cell(r, 8)) or "-",
                "pv_qty": pv_qty,
                "inv_50_qty": inv_50,
                "inv_125_qty": inv_125,
                "categories": categories,
                "onsite_count": onsite_cnt,
                "inferred_count": inferred_cnt,
                "required_count": req_cnt,
                "readiness_pct": readiness_pct,
                "missing_items": missing_labels,
                "unclaimed_items": unclaimed_labels,
                "actual_progress_pct": matched["actual_progress_pct"] if matched else 0.0,
                "is_energized": matched["is_energized"] if matched else False,
                "is_cc": is_cc
            })
        return results

    def _parse_carport(self, rows: List[List[str]], by_norm: Dict, by_order: Dict) -> List[Dict[str, Any]]:
        results = []
        # Data starts at index 3 (Row 4 in Google Sheet)
        for ri in range(3, len(rows)):
            r = rows[ri]
            site_name = _clean_str(self._cell(r, 6))
            if not site_name or site_name.isdigit():
                continue
            matched = self._match_project(site_name, "", by_norm, by_order)
            lot_raw = _clean_str(self._cell(r, 5))
            lot = matched["lot"] if matched and matched.get("lot") else (lot_raw or "-")
            is_cc = matched["is_cc"] if matched else _is_cc_lot(lot)

            mfg_status = _clean_str(self._cell(r, 18)) or "รอดำเนินการ"
            sl = mfg_status.lower()
            if any(k in sl for k in ("จัดส่งแล้ว", "ส่งแล้ว", "done", "เสร็จ", "onsite")):
                st_code = "DELIVERED"
            elif any(k in sl for k in ("รอจัดส่ง", "กำลังผลิต", "ผลิต", "สั่ง")):
                st_code = "IN_PROGRESS"
            else:
                st_code = "PENDING"

            sizes = {
                "3x14": _safe_int(self._cell(r, 11)),
                "3x20": _safe_int(self._cell(r, 12)),
                "3x27": _safe_int(self._cell(r, 13)),
                "3x34": _safe_int(self._cell(r, 14)),
                "3x40": _safe_int(self._cell(r, 15)),
            }
            total_tables = sum(sizes.values())

            results.append({
                "row_no": ri + 1,
                "project_id": matched["id"] if matched else "",
                "name": matched["name"] if matched else site_name,
                "province": _clean_str(self._cell(r, 1)) or "-",
                "start_date": _clean_str(self._cell(r, 3)) or _clean_str(self._cell(r, 2)) or "-",
                "lot": lot,
                "carport_type": _clean_str(self._cell(r, 8)) or "Standard",
                "capacity_kwp": round(_safe_float(self._cell(r, 9), 0.0) or 0.0, 2),
                "pv_panels": _safe_int(self._cell(r, 10)),
                "sizes": sizes,
                "total_tables": total_tables,
                "kpg_plan": _clean_str(self._cell(r, 16)) or "-",
                "factory_plan": _clean_str(self._cell(r, 17)) or "-",
                "mfg_status": mfg_status,
                "status_code": st_code,
                "delivery_date": _clean_str(self._cell(r, 19)) or "-",
                "manufacturer": _clean_str(self._cell(r, 20)) or "-",
                "adaptor_qty": _safe_int(self._cell(r, 21)),
                "is_cc": is_cc
            })
        return results

    def _parse_panel_stock(self, rows: List[List[str]], by_norm: Dict, by_order: Dict) -> Dict[str, Any]:
        # Top section R2..R13: Current panel stock & inter-site transfers
        stock_715 = _safe_int(self._cell(rows[2], 1)) if len(rows) > 2 else 0
        stock_725 = _safe_int(self._cell(rows[2], 2)) if len(rows) > 2 else 0
        stock_730 = _safe_int(self._cell(rows[2], 3)) if len(rows) > 2 else 0
        net_715 = _safe_int(self._cell(rows[13], 1)) if len(rows) > 13 else stock_715
        net_725 = _safe_int(self._cell(rows[13], 2)) if len(rows) > 13 else stock_725
        net_730 = _safe_int(self._cell(rows[13], 3)) if len(rows) > 13 else stock_730

        transfers = []
        for ri in range(3, min(13, len(rows))):
            r = rows[ri]
            src_name = _clean_str(self._cell(r, 0))
            if not src_name or src_name.lower() == "sum":
                continue
            q715 = _safe_int(self._cell(r, 1))
            q725 = _safe_int(self._cell(r, 2))
            q730 = _safe_int(self._cell(r, 3))
            note = _clean_str(self._cell(r, 4))
            if q715 or q725 or q730 or note:
                transfers.append({
                    "source": src_name,
                    "qty_715": q715,
                    "qty_725": q725,
                    "qty_730": q730,
                    "total_qty": q715 + q725 + q730,
                    "destination_note": note or "คลังสต็อก"
                })

        # Bottom section R18+: Allocation demand table
        allocations = []
        for ri in range(18, len(rows)):
            r = rows[ri]
            site_name = _clean_str(self._cell(r, 4))
            if not site_name or site_name.isdigit():
                continue
            matched = self._match_project(site_name, "", by_norm, by_order)
            lot = _clean_str(self._cell(r, 5)) or (matched["lot"] if matched else "-")
            allocations.append({
                "project_id": matched["id"] if matched else "",
                "name": matched["name"] if matched else site_name,
                "lot": lot,
                "capacity_kwp": round(_safe_float(self._cell(r, 6), 0.0) or 0.0, 2),
                "installation_type": _clean_str(self._cell(r, 9)) or "-",
                "pv_715": _safe_int(self._cell(r, 10)),
                "pv_725": _safe_int(self._cell(r, 11)),
                "pv_730": _safe_int(self._cell(r, 12)),
                "inv_50": _safe_int(self._cell(r, 13)),
                "inv_125": _safe_int(self._cell(r, 14)),
                "rsd": _safe_int(self._cell(r, 15)),
                "logger": _safe_int(self._cell(r, 16)),
                "is_cc": matched["is_cc"] if matched else _is_cc_lot(lot)
            })

        return {
            "summary": {
                "available_715": stock_715,
                "available_725": stock_725,
                "available_730": stock_730,
                "available_total": stock_715 + stock_725 + stock_730,
                "net_balance_715": net_715,
                "net_balance_725": net_725,
                "net_balance_730": net_730,
            },
            "transfers": transfers,
            "allocations": allocations
        }

    def _parse_inv_house(self, rows: List[List[str]], by_norm: Dict, by_order: Dict) -> List[Dict[str, Any]]:
        results = []
        # Data starts at index 4 (Row 5 in Google Sheet)
        for ri in range(4, len(rows)):
            r = rows[ri]
            site_name = _clean_str(self._cell(r, 2))
            if not site_name or site_name.isdigit():
                continue
            matched = self._match_project(site_name, "", by_norm, by_order)
            lot = matched["lot"] if matched else "-"
            status_raw = _clean_str(self._cell(r, 5)) or "-"
            round_raw = _clean_str(self._cell(r, 10)) or "-"
            is_delivered = ("ได้รับ" in status_raw) or ("ส่งแล้ว" in round_raw) or ("done" in status_raw.lower())
            loc_raw = _clean_str(self._cell(r, 9))
            maps_url = loc_raw if loc_raw.startswith("http") else (f"https://www.google.com/maps/search/?api=1&query={requests.utils.quote(loc_raw)}" if loc_raw else "")

            results.append({
                "row_no": ri + 1,
                "project_id": matched["id"] if matched else "",
                "name": matched["name"] if matched else site_name,
                "lot": lot,
                "house_1": _clean_str(self._cell(r, 3)) or "-",
                "house_2": _clean_str(self._cell(r, 4)) or "-",
                "status": status_raw,
                "is_delivered": is_delivered,
                "receiver_name": _clean_str(self._cell(r, 6)) or "-",
                "receiver_phone": _clean_str(self._cell(r, 7)) or "-",
                "province": _clean_str(self._cell(r, 8)) or "-",
                "location_label": loc_raw or "-",
                "maps_url": maps_url,
                "delivery_round": round_raw,
                "is_cc": matched["is_cc"] if matched else False
            })
        return results

    def refresh_all(self) -> Dict[str, Any]:
        with self.lock:
            if self.is_syncing:
                return {"synced": False, "message": "Sync already in progress"}
            self.is_syncing = True

        try:
            gids = {
                "permit": GID_PERMIT,
                "ntp": GID_NTP,
                "equipment": GID_EQUIPMENT,
                "carport": GID_CARPORT,
                "panel_stock": GID_PANEL_STOCK,
                "inv_house": GID_INV_HOUSE,
            }
            fetched: Dict[str, List[List[str]]] = {}
            errors: Dict[str, str] = {}

            def _worker(item):
                k, g = item
                return k, self._fetch_csv(g)

            with ThreadPoolExecutor(max_workers=6) as ex:
                futs = {ex.submit(_worker, kv): kv[0] for kv in gids.items()}
                for fut, k in futs.items():
                    try:
                        _, rows = fut.result()
                        fetched[k] = rows
                    except Exception as ex_err:
                        errors[k] = str(ex_err)

            by_norm, by_order, _ = self._build_project_lookup()

            new_data = dict(self.data)
            if "permit" in fetched:
                new_data["permit_rows"] = self._parse_permit(fetched["permit"], by_norm, by_order)
            if "ntp" in fetched:
                new_data["ntp_rows"] = self._parse_ntp(fetched["ntp"], by_norm, by_order)
            if "equipment" in fetched:
                new_data["equipment_rows"] = self._parse_equipment(fetched["equipment"], by_norm, by_order)
            if "carport" in fetched:
                new_data["carport_rows"] = self._parse_carport(fetched["carport"], by_norm, by_order)
            if "panel_stock" in fetched:
                new_data["panel_stock"] = self._parse_panel_stock(fetched["panel_stock"], by_norm, by_order)
            if "inv_house" in fetched:
                new_data["inv_house_rows"] = self._parse_inv_house(fetched["inv_house"], by_norm, by_order)

            now_ts = time.time()
            now_str = bkk_now().strftime("%Y-%m-%d %H:%M:%S")
            new_data["synced_at"] = now_str

            with self.lock:
                self.data = new_data
                self.last_sync_ts = now_ts
                self.last_sync_str = now_str
                self._save_cache()

            print(
                f"[OpsIntel] Synced 6 read-only tabs from {self.sheet_id}: "
                f"permit={len(new_data['permit_rows'])}, ntp={len(new_data['ntp_rows'])}, "
                f"equip={len(new_data['equipment_rows'])}, carport={len(new_data['carport_rows'])}, "
                f"inv_house={len(new_data['inv_house_rows'])} | errors={len(errors)}"
            )
            return {
                "synced": True,
                "synced_at": now_str,
                "counts": {
                    "permit": len(new_data["permit_rows"]),
                    "ntp": len(new_data["ntp_rows"]),
                    "equipment": len(new_data["equipment_rows"]),
                    "carport": len(new_data["carport_rows"]),
                    "inv_house": len(new_data["inv_house_rows"])
                },
                "errors": errors
            }
        finally:
            with self.lock:
                self.is_syncing = False

    def ensure_fresh(self):
        needs_initial = not self.data.get("permit_rows") or not self.data.get("ntp_rows")
        is_stale = (time.time() - self.last_sync_ts) > OPS_CACHE_TTL_SEC
        if needs_initial:
            self.refresh_all()
        elif is_stale and not self.is_syncing:
            threading.Thread(target=self.refresh_all, daemon=True).start()

    def get_permit_map_payload(self, include_cc: bool = False) -> Dict[str, Any]:
        self.ensure_fresh()
        all_rows = self.data.get("permit_rows", [])
        rows = all_rows if include_cc else [r for r in all_rows if not r.get("is_cc")]

        gps_pins = [r for r in rows if r.get("lat") is not None and r.get("lng") is not None]
        pipeline_keys = [
            ("deed", "โฉนดที่ดิน"),
            ("land_use", "ขอใช้ประโยชน์ที่ดิน"),
            ("drawing", "Drawing & เซ็นแบบ"),
            ("o1", "ใบอนุญาต อ.1"),
            ("rorngor4", "ใบอนุญาต รง.4"),
            ("porkor2", "ใบอนุญาต พค.2"),
            ("parallel", "ขอขนานไฟ (PEA/MEA)"),
            ("erc", "ใบผลิตฯ (ERC)"),
        ]
        pipeline = []
        for k, lbl in pipeline_keys:
            app_cnt = sum(1 for r in rows if r["permits"][k]["status"] == "APPROVED")
            sub_cnt = sum(1 for r in rows if r["permits"][k]["status"] == "SUBMITTED")
            iss_cnt = sum(1 for r in rows if r["permits"][k]["status"] == "ISSUE")
            pen_cnt = len(rows) - app_cnt - sub_cnt - iss_cnt
            pipeline.append({
                "key": k,
                "label": lbl,
                "approved": app_cnt,
                "submitted": sub_cnt,
                "issue": iss_cnt,
                "pending": pen_cnt,
                "total": len(rows)
            })

        regions = sorted(list(set(r["region"] for r in rows if r.get("region") and r["region"] != "-")))
        provinces = sorted(list(set(r["province"] for r in rows if r.get("province") and r["province"] != "-")))
        contractors = sorted(list(set(r["contractor"] for r in rows if r.get("contractor") and r["contractor"] != "-")))
        lots = sorted(list(set(r["lot"] for r in rows if r.get("lot") and r["lot"] != "-")))

        pr_vals = [r["pvsyst_pr"] for r in rows if r.get("pvsyst_pr") is not None and r["pvsyst_pr"] > 0]
        avg_pr = round(sum(pr_vals) / len(pr_vals), 2) if pr_vals else 0.0
        total_yield_mwh = round(sum((r.get("pvsyst_yield") or 0.0) for r in rows) / 1000.0, 2)

        return {
            "synced_at": self.last_sync_str,
            "include_cc": include_cc,
            "summary": {
                "total_sites": len(rows),
                "gps_mapped_sites": len(gps_pins),
                "o1_approved": sum(1 for r in rows if r["permits"]["o1"]["status"] == "APPROVED"),
                "o1_submitted": sum(1 for r in rows if r["permits"]["o1"]["status"] == "SUBMITTED"),
                "parallel_active": sum(1 for r in rows if r["permits"]["parallel"]["status"] in ("APPROVED", "SUBMITTED")),
                "avg_pr_ratio": avg_pr,
                "total_yield_mwh": total_yield_mwh,
                "energized_sites": sum(1 for r in rows if r.get("is_energized"))
            },
            "pipeline": pipeline,
            "filters": {
                "regions": regions,
                "provinces": provinces,
                "contractors": contractors,
                "lots": lots
            },
            "rows": rows
        }

    def get_ntp_radar_payload(self, include_cc: bool = False) -> Dict[str, Any]:
        self.ensure_fresh()
        all_rows = self.data.get("ntp_rows", [])
        rows = all_rows if include_cc else [r for r in all_rows if not r.get("is_cc")]

        c_exp_act = sum(1 for r in rows if r["ntp_state"] == "EXPIRED_ACTIVE")
        c_soon = sum(1 for r in rows if r["ntp_state"] == "EXPIRING_SOON")
        c_on_time = sum(1 for r in rows if r["ntp_state"] == "ACTIVE_ON_TIME")
        c_unsigned = sum(1 for r in rows if r["ntp_state"] == "UNSIGNED")
        c_done = sum(1 for r in rows if r["ntp_state"] == "COMPLETED_ENERGIZED")
        exp_mwp = round(sum(r["capacity_kwp"] for r in rows if r["ntp_state"] == "EXPIRED_ACTIVE") / 1000.0, 2)

        # Lot breakdown for ApexCharts
        lot_map: Dict[str, Dict[str, int]] = {}
        for r in rows:
            l = r["lot"] or "อื่นๆ"
            if l not in lot_map:
                lot_map[l] = {"EXPIRED_ACTIVE": 0, "EXPIRING_SOON": 0, "ACTIVE_ON_TIME": 0, "UNSIGNED": 0, "COMPLETED_ENERGIZED": 0}
            lot_map[l][r["ntp_state"]] = lot_map[l].get(r["ntp_state"], 0) + 1

        lots = sorted(lot_map.keys())
        lot_breakdown = [{"lot": l, **lot_map[l]} for l in lots]

        return {
            "synced_at": self.last_sync_str,
            "include_cc": include_cc,
            "summary": {
                "total_sites": len(rows),
                "expired_active": c_exp_act,
                "expired_active_mwp": exp_mwp,
                "expiring_soon": c_soon,
                "active_on_time": c_on_time,
                "unsigned": c_unsigned,
                "completed_energized": c_done
            },
            "lots": lots,
            "lot_breakdown": lot_breakdown,
            "rows": rows
        }

    def get_equipment_payload(self, include_cc: bool = False) -> Dict[str, Any]:
        self.ensure_fresh()
        eq_all = self.data.get("equipment_rows", [])
        cp_all = self.data.get("carport_rows", [])
        ih_all = self.data.get("inv_house_rows", [])
        ps = self.data.get("panel_stock", {"summary": {}, "transfers": [], "allocations": []})

        eq_rows = eq_all if include_cc else [r for r in eq_all if not r.get("is_cc")]
        cp_rows = cp_all if include_cc else [r for r in cp_all if not r.get("is_cc")]
        ih_rows = ih_all if include_cc else [r for r in ih_all if not r.get("is_cc")]
        alloc_rows = ps.get("allocations", [])
        if not include_cc:
            alloc_rows = [r for r in alloc_rows if not r.get("is_cc")]

        cat_defs = [
            ("inv_house", "Inverter House"),
            ("mounting", "Mounting"),
            ("pv", "PV Panel"),
            ("rsd", "RSD"),
            ("inverter", "Inverter"),
            ("dc_cable", "สาย DC"),
            ("sensor", "Sensor"),
            ("ee_panel", "EE Panel"),
            ("transformer", "Transformer"),
            ("ctpt", "MV CTPT"),
        ]
        category_stats = []
        for k, lbl in cat_defs:
            sheet_ons = sum(1 for r in eq_rows if r["categories"][k]["status"] == "ONSITE")
            inf_ons = sum(1 for r in eq_rows if r["categories"][k]["status"] == "INFERRED_ONSITE")
            ons = sheet_ons + inf_ons
            pen = sum(1 for r in eq_rows if r["categories"][k]["status"] == "PENDING")
            na = sum(1 for r in eq_rows if r["categories"][k]["status"] == "NA")
            req = ons + pen
            pct = round((ons / req) * 100, 1) if req > 0 else 100.0
            category_stats.append({
                "key": k,
                "label": lbl,
                "onsite": ons,
                "sheet_onsite": sheet_ons,
                "inferred_onsite": inf_ons,
                "pending": pen,
                "na": na,
                "required": req,
                "ready_pct": pct
            })

        # Sort bottlenecks by most TRUE pending sites first
        bottleneck = max(category_stats, key=lambda c: c["pending"]) if category_stats else {"label": "-", "pending": 0}
        avg_readiness = round(sum(r["readiness_pct"] for r in eq_rows) / len(eq_rows), 1) if eq_rows else 0.0
        fully_ready = sum(1 for r in eq_rows if r["readiness_pct"] >= 100.0)
        unclaimed_sites_count = sum(1 for r in eq_rows if (r.get("inferred_count") or 0) > 0)

        cp_delivered = sum(1 for r in cp_rows if r["status_code"] == "DELIVERED")
        cp_pending = len(cp_rows) - cp_delivered
        ih_delivered = sum(1 for r in ih_rows if r["is_delivered"])

        lots = sorted(list(set(r["lot"] for r in eq_rows if r.get("lot") and r["lot"] != "-")))
        contractors = sorted(list(set(r["contractor"] for r in eq_rows if r.get("contractor") and r["contractor"] != "-")))

        return {
            "synced_at": self.last_sync_str,
            "include_cc": include_cc,
            "summary": {
                "total_sites": len(eq_rows),
                "avg_readiness_pct": avg_readiness,
                "fully_ready_sites": fully_ready,
                "unclaimed_sites_count": unclaimed_sites_count,
                "bottleneck_label": bottleneck["label"],
                "bottleneck_pending": bottleneck["pending"],
                "carport_total": len(cp_rows),
                "carport_delivered": cp_delivered,
                "carport_pending": cp_pending,
                "inv_house_total": len(ih_rows),
                "inv_house_delivered": ih_delivered,
                "panel_stock_total": ps.get("summary", {}).get("available_total", 0)
            },
            "category_stats": category_stats,
            "filters": {
                "lots": lots,
                "contractors": contractors
            },
            "equipment_rows": eq_rows,
            "carport_rows": cp_rows,
            "panel_stock": {
                "summary": ps.get("summary", {}),
                "transfers": ps.get("transfers", []),
                "allocations": alloc_rows
            },
            "inv_house_rows": ih_rows
        }
