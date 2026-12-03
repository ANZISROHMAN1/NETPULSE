#!/usr/bin/env python3
"""
Dashboard Monitoring Tiket Harian - NETPULSE
Sumber data : Google Sheet (tab DASHBOARD, _DASH_CACHE, Service_Area)
Jalankan    : python3 server.py   lalu buka http://localhost:8765
"""
import csv
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

SHEET_ID = "1Pu8n4tt0TiPec1_j31HJ5FgZdCPCuBwH6SWrEiXg7Bg"
GID_DASHBOARD = "1357353552"
GID_CACHE = "366740069"
GID_SA = "821202101"
GID_PROGNOSA = "525075975"
GID_DATA_IH = "981177812"

PORT = int(os.environ.get("PORT", "8765"))
CACHE_TTL = 45  # detik

BASE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(BASE, "static")
CACHE_FILE = os.path.join(BASE, "cache_payload.json")
SNAPSHOT_FILE = os.path.join(BASE, "snapshot.csv")

_lock = threading.Lock()
_state = {"payload": None, "fetched_at": 0}


# ----------------------------------------------------------------- download
def download_sheet_csv(gid):
    url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/export?format=csv&gid={gid}"
    try:
        out = subprocess.run(
            ["curl", "-sSL", "-f", "--max-time", "30", url],
            capture_output=True, timeout=40,
        )
        if out.returncode == 0 and out.stdout:
            return out.stdout.decode("utf-8", errors="replace")
    except Exception:
        pass
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8", errors="replace")
    except Exception as e:
        raise RuntimeError(f"Gagal mengunduh sheet gid={gid}: {e}")


def read_file(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


# ------------------------------------------------------------------ parser
def num(s):
    s = (s or "").strip()
    if not s:
        return None
    pct = s.endswith("%")
    s = s.replace(",", "").rstrip("%")
    try:
        v = float(s)
    except ValueError:
        return None
    if pct:
        return round(v, 2)
    return int(v) if v.is_integer() else v


def cell(r, i):
    return r[i].strip() if i < len(r) else ""


def quad(r, start):
    return {
        "diamond": num(cell(r, start)),
        "platinum": num(cell(r, start + 1)),
        "reguler": num(cell(r, start + 2)),
        "total": num(cell(r, start + 3)),
    }


def parse_block(rows, header_idx, names):
    left, right = [], []
    j = header_idx + 2
    while j < len(rows):
        r = rows[j]
        a, b = cell(r, 0), cell(r, 14)
        if not a and not b:
            break
        if a and a != "SERVICE AREA":
            left.append({"name": a, names[0]: quad(r, 1), names[1]: quad(r, 5), names[2]: quad(r, 9)})
        if b:
            right.append({"sto": b, "sa": cell(r, 15),
                          names[0]: quad(r, 16), names[1]: quad(r, 20), names[2]: quad(r, 24)})
        j += 1
    return left, right


def parse_sheet(text):
    text = text.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
    rows = [r for r in csv.reader(io.StringIO(text))]
    data = {"meta": {}, "cards": {}, "lis": {"sa": [], "sto": []}, "ag": {"sa": [], "sto": []}, "ttr": []}

    for i, r in enumerate(rows):
        c0 = cell(r, 0)
        if c0.startswith("📊"):
            data["meta"]["title"] = c0.replace("📊", "").strip()
        elif c0 == "Tanggal":
            data["meta"].update(tanggal=cell(r, 1), district=cell(r, 3),
                                service_area=cell(r, 5), update=cell(r, 6).replace("Update:", "").strip())
            if i + 1 < len(rows):
                n = rows[i + 1]
                data["meta"]["filters"] = {"IS_GAUL": cell(n, 1), "IS_GAMAS": cell(n, 3),
                                           "JENIS_TIKET2": cell(n, 5), "IS_FFG": cell(n, 7)}
        elif c0 == "TOTAL TIKET" and i + 1 < len(rows):
            v = rows[i + 1]
            data["cards"] = {"total": num(cell(v, 0)), "hvc": num(cell(v, 2)), "reguler": num(cell(v, 4)),
                             "sto_aktif": num(cell(v, 6)), "sa_aktif": num(cell(v, 8))}
        elif c0 == "SERVICE AREA" and "LIS Pelanggan" in r:
            sa, sto = parse_block(rows, i, ["ggn", "lis", "avail"])
            data["lis"] = {"sa": sa, "sto": sto}
        elif c0 == "SERVICE AREA" and "Assurance Guarantee" in r:
            sa, sto = parse_block(rows, i, ["ggn", "gaul", "ag"])
            data["ag"] = {"sa": sa, "sto": sto}
        elif c0 == "TTR COMPLY":
            j = i + 3
            while j < len(rows) and cell(rows[j], 0):
                r2 = rows[j]
                grp = lambda s: {"comply": num(cell(r2, s)), "not_comply": num(cell(r2, s + 1)),
                                 "total": num(cell(r2, s + 2))}
                data["ttr"].append({"sto": cell(r2, 0), "sa": cell(r2, 1), "total": num(cell(r2, 2)),
                                    "diamond": grp(3), "manja": grp(6), "platinum": grp(9), "reguler": grp(12)})
                j += 1
    return data


def parse_tickets(cache_text):
    rows = list(csv.reader(io.StringIO(cache_text)))
    raw_tickets = []
    for r in rows[1:]:
        if len(r) > 17 and r[6].strip() == '1' and r[7].strip() == '0':  # KPI_TTR == 1 and WSA_EXCLUDE == 0
            raw_tickets.append([
                r[1].strip() or r[0].strip(),  # 0: date (YYYY-MM-DD)
                r[2].strip(),                  # 1: sto
                r[3].strip(),                  # 2: district
                r[4].strip(),                  # 3: sa
                r[5].strip(),                  # 4: type (HVC / REGULER)
                r[8].strip(),                  # 5: is_gaul (1 / 0)
                r[9].strip(),                  # 6: is_gamas (1 / 0)
                r[10].strip(),                 # 7: jenis_tiket2
                r[11].strip(),                 # 8: is_ffg (1 / 0)
                r[12].strip(),                 # 9: hvc_flag
                r[14].strip(),                 # 10: c3 (1 / 0)
                r[15].strip(),                 # 11: c3m (1 / 0)
                r[16].strip(),                 # 12: c6 (1 / 0)
                r[17].strip(),                 # 13: c24 (1 / 0)
                r[18].strip() if len(r) > 18 else "", # 14: trouble_no
                r[19].strip() if len(r) > 19 else "", # 15: no_inet
                r[13].strip() if len(r) > 13 else "", # 16: manja_flag
            ])
    # Batasi tepat ke 30 tanggal terbaru (sesuai "30 HARI TERAKHIR" pada sheet DASHBOARD)
    top30_dates = set(sorted(set(t[0] for t in raw_tickets if t[0]), reverse=True)[:30])
    return [t for t in raw_tickets if t[0] in top30_dates]


def fetch_tickets_from_data_ih():
    """Fallback langsung ke tab Data IH No. 5 jika _DASH_CACHE sedang kosong/rebuild."""
    tq = "select A, B, C, Q, W, Z, AB, AJ, AT, BI, CC, CG, CH, CI, CJ, CL, CP, CQ where AM = 1 and BF = 0 order by B desc limit 6500"
    url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/gviz/tq?tqx=out:csv&gid={GID_DATA_IH}&tq=" + quote(tq)
    txt = ""
    try:
        out = subprocess.run(
            ["curl", "-sSL", "-f", "--max-time", "30", url],
            capture_output=True, timeout=40,
        )
        if out.returncode == 0 and out.stdout:
            txt = out.stdout.decode("utf-8", errors="replace")
    except Exception:
        pass
    if not txt:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            txt = r.read().decode("utf-8", errors="replace")

    rows = list(csv.reader(io.StringIO(txt)))
    tickets = []
    seen_inc = set()
    seen_dates = set()
    for r in rows[1:]:
        if len(r) < 18:
            continue
        dper = r[1].strip()
        if len(dper) == 8 and dper.isdigit():
            date_iso = f"{dper[:4]}-{dper[4:6]}-{dper[6:8]}"
        else:
            continue
        if len(seen_dates) >= 30 and date_iso not in seen_dates:
            continue
        inc = r[2].strip()
        if inc:
            if inc in seen_inc:
                continue
            seen_inc.add(inc)
        seen_dates.add(date_iso)
        hvc_flag = r[5].strip()
        simp_hvc = r[10].strip()
        if not simp_hvc:
            simp_hvc = "HVC" if hvc_flag in ("HVC_DIAMOND", "HVC_PLATINUM") else "REGULER"
        tickets.append([
            date_iso,       # 0: date
            r[7].strip(),   # 1: sto
            r[17].strip(),  # 2: district
            r[16].strip(),  # 3: sa
            simp_hvc,       # 4: type (HVC / REGULER)
            r[8].strip(),   # 5: is_gaul
            r[4].strip(),   # 6: is_gamas
            r[3].strip(),   # 7: jenis_tiket2
            r[9].strip(),   # 8: is_ffg
            hvc_flag,       # 9: hvc_flag
            r[12].strip(),  # 10: c3
            r[13].strip(),  # 11: c3m
            r[14].strip(),  # 12: c6
            r[15].strip(),  # 13: c24
            inc,            # 14: trouble_no
            r[6].strip(),   # 15: no_inet
            r[11].strip(),  # 16: manja_flag
        ])
    return tickets


def parse_lis(sa_text):
    rows = list(csv.reader(io.StringIO(sa_text)))
    lis_map = {}
    for r in rows[2:]:
        if len(r) > 6 and r[2]:
            sto = r[2].strip()
            def to_n(val):
                try: return int(val.replace(',', ''))
                except: return 0
            lis_map[sto] = {
                "district": r[0].strip(),
                "sa": r[1].strip(),
                "sto": sto,
                "total": to_n(r[3]),
                "dia": to_n(r[4]),
                "plat": to_n(r[5]),
                "reg": to_n(r[6]),
            }
    return lis_map


def parse_prognosa(text):
    if not text:
        return {"meta": {}, "sections": []}
    text = text.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
    rows = [r for r in csv.reader(io.StringIO(text))]
    date_re = re.compile(r"^\d{1,2}/\d{1,2}/\d{4}$")

    meta = {
        "title": cell(rows[0], 0) if len(rows) > 0 else "DASHBOARD V2 – PROGNOSA SERVICE AVAILABILITY",
        "district": cell(rows[1], 1) if len(rows) > 1 else "BOGOR",
        "service_area": cell(rows[1], 3) if len(rows) > 1 else "SEMUA SERVICE AREA",
        "sto": cell(rows[1], 5) if len(rows) > 1 else "SEMUA STO",
        "periode": cell(rows[2], 1) if len(rows) > 2 else "",
        "hari_observasi": cell(rows[2], 3) if len(rows) > 2 else "",
        "target_sa": cell(rows[2], 5) if len(rows) > 2 else "98.52%",
        "note": cell(rows[3], 0) if len(rows) > 3 else "",
    }

    sections = []
    i = 0
    while i < len(rows):
        r = rows[i]
        if cell(r, 0) == "District" and cell(r, 1) == "Service Area" and cell(r, 2) == "STO":
            if len(sections) == 0:
                sec_title = "PROGNOSA SERVICE AVAILABILITY"
                sec_key = "service_availability"
            else:
                sec_title = ""
                for back in range(i - 1, max(-1, i - 5), -1):
                    t = cell(rows[back], 0)
                    if t and not cell(rows[back], 1):
                        sec_title = t
                        break
                if not sec_title:
                    sec_title = f"SECTION {len(sections) + 1}"
                slug = re.sub(r"[^a-z0-9]+", "_", sec_title.lower()).strip("_")
                sec_key = slug or f"sec_{len(sections) + 1}"

            date_cols = []
            metric_cols = []
            for c_idx in range(3, len(r)):
                h = cell(r, c_idx)
                if not h:
                    continue
                if date_re.match(h):
                    date_cols.append((c_idx, h))
                else:
                    metric_cols.append((c_idx, h))

            sec_rows = []
            j = i + 1
            while j < len(rows):
                dr = rows[j]
                d_val = cell(dr, 0)
                sa_val = cell(dr, 1)
                sto_val = cell(dr, 2)
                if not d_val and not sa_val and not sto_val:
                    break
                if d_val == "District" and sa_val == "Service Area":
                    break
                level = "sto" if sto_val else ("sa" if sa_val else "district")
                daily = []
                for c_idx, _ in date_cols:
                    v = num(cell(dr, c_idx))
                    daily.append(0 if v is None else v)
                metrics = [cell(dr, c_idx) for c_idx, _ in metric_cols]
                sec_rows.append({
                    "level": level,
                    "district": d_val,
                    "sa": sa_val,
                    "sto": sto_val,
                    "daily": daily,
                    "metrics": metrics,
                })
                j += 1

            sections.append({
                "key": sec_key,
                "title": sec_title,
                "dates": [h for _, h in date_cols],
                "metric_headers": [h for _, h in metric_cols],
                "rows": sec_rows,
            })
            i = j
        else:
            i += 1

    return {"meta": meta, "sections": sections}


def get_payload(force=False):
    with _lock:
        fresh = _state.get("payload") and (time.time() - _state.get("fetched_at", 0) < CACHE_TTL)
        if fresh and not force:
            return _state["payload"]
        try:
            def safe_download(gid):
                try:
                    return download_sheet_csv(gid)
                except Exception:
                    return ""

            with ThreadPoolExecutor(max_workers=4) as ex:
                fut_dash = ex.submit(download_sheet_csv, GID_DASHBOARD)
                fut_cache = ex.submit(download_sheet_csv, GID_CACHE)
                fut_sa = ex.submit(download_sheet_csv, GID_SA)
                fut_prog = ex.submit(safe_download, GID_PROGNOSA)

                text_dash = fut_dash.result()
                text_cache = fut_cache.result()
                text_sa = fut_sa.result()
                text_prog = fut_prog.result()

            dash_data = parse_sheet(text_dash)
            tickets = parse_tickets(text_cache)
            lis_map = parse_lis(text_sa)
            prognosa_data = parse_prognosa(text_prog)

            # Fallback prognosa cache jika gagal download sementara
            if not prognosa_data.get("sections"):
                if _state.get("payload") and _state["payload"].get("prognosa", {}).get("sections"):
                    prognosa_data = _state["payload"]["prognosa"]
                elif os.path.exists(CACHE_FILE):
                    try:
                        with open(CACHE_FILE, "r", encoding="utf-8") as f:
                            saved = json.load(f)
                            if saved.get("prognosa", {}).get("sections"):
                                prognosa_data = saved["prognosa"]
                    except Exception:
                        pass

            # Jika _DASH_CACHE di Google Sheet sedang kosong/rebuild, tarik langsung data live dari Data IH No. 5
            if len(tickets) == 0:
                try:
                    tickets = fetch_tickets_from_data_ih()
                except Exception:
                    pass

            # Jika masih kosong, gunakan cache tiket terakhir yang valid
            if len(tickets) == 0:
                if _state.get("payload") and len(_state["payload"].get("tickets", [])) > 0:
                    tickets = _state["payload"]["tickets"]
                elif os.path.exists(CACHE_FILE):
                    try:
                        with open(CACHE_FILE, "r", encoding="utf-8") as f:
                            saved = json.load(f)
                            if len(saved.get("tickets", [])) > 0:
                                tickets = saved["tickets"]
                    except Exception:
                        pass

            dates = sorted(list(set(t[0] for t in tickets)), reverse=True)
            districts = sorted(list(set(t[2] for t in tickets if t[2])))
            service_areas = sorted(list(set(t[3] for t in tickets if t[3])))
            jenis_options = sorted(list(set(t[7] for t in tickets if t[7])))

            payload = {
                "source": "live",
                "fetched_at": time.time(),
                "sheet_url": f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit?gid={GID_DASHBOARD}",
                "prognosa_sheet_url": f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit?gid={GID_PROGNOSA}",
                "data": dash_data,
                "prognosa": prognosa_data,
                "dates": dates,
                "districts": districts,
                "service_areas": service_areas,
                "jenis_options": jenis_options,
                "lis_map": lis_map,
                "tickets": tickets,
            }
            _state["payload"] = payload
            _state["fetched_at"] = time.time()
            with open(CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            return payload
        except Exception as e:
            if os.path.exists(CACHE_FILE):
                try:
                    with open(CACHE_FILE, "r", encoding="utf-8") as f:
                        payload = json.load(f)
                        payload["source"] = "cache"
                        return payload
                except Exception:
                    pass
            # Fallback snapshot
            if os.path.exists(SNAPSHOT_FILE):
                dash_data = parse_sheet(read_file(SNAPSHOT_FILE))
                return {
                    "source": "snapshot",
                    "fetched_at": time.time(),
                    "sheet_url": f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit?gid={GID_DASHBOARD}",
                    "data": dash_data,
                    "dates": ["2026-11-02"],
                    "districts": ["BOGOR"],
                    "service_areas": ["BOGOR", "CIBINONG", "CILEUNGSI", "SUKABUMI", "SEMPLAK", "CIAWI", "PAGELARAN", "CIBADAK", "DRAMAGA", "KEDUNGHALANG", "PASIR MAUNG"],
                    "jenis_options": ["FISIK", "LOGIK"],
                    "lis_map": {},
                    "tickets": [],
                }
            raise


# ------------------------------------------------------------------ server
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _send(self, code, body, ctype):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            return self._send(200, read_file(os.path.join(STATIC, "index.html")), "text/html; charset=utf-8")
        if url.path in ("/logo.jpg", "/favicon.ico", "/logo.png"):
            logo_path = os.path.join(STATIC, "logo.jpg")
            if os.path.exists(logo_path):
                with open(logo_path, "rb") as f:
                    return self._send(200, f.read(), "image/jpeg")
        if url.path == "/api/data":
            force = parse_qs(url.query).get("force", ["0"])[0] == "1"
            try:
                payload = get_payload(force)
                return self._send(200, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                return self._send(500, json.dumps({"error": str(e)}), "application/json; charset=utf-8")
        self._send(404, "Not found", "text/plain")


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"NETPULSE Server aktif di http://localhost:{PORT}  (Ctrl+C untuk berhenti)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nDihentikan.")


if __name__ == "__main__":
    main()
