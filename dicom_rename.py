# -*- coding: utf-8 -*-
"""
DICOM Rename - Doi ten thu muc DICOM theo ten benh nhan trong metadata.

Chay offline 100%, chi can Python 3.8+ (thu vien chuan, khong can cai them gi).
    - Giao dien:      python dicom_rename.py
    - Dong lenh:      python dicom_rename.py --cli "D:\\DuLieu" [--apply] [--template "{name}"]
    - Hoan tac:       python dicom_rename.py --undo "D:\\DuLieu\\dicom_rename_log_....csv"
"""

import csv
import datetime as _dt
import os
import re
import struct
import sys
import threading
import unicodedata
import zlib

APP_NAME = "DICOM Rename"
APP_VERSION = "1.1"

# ----------------------------------------------------------------------------
#  Doc header DICOM (khong can thu vien ngoai)
# ----------------------------------------------------------------------------

WANTED_TAGS = {
    0x00080005: "charset",
    0x00080020: "study_date",
    0x00080060: "modality",
    0x00081030: "study_desc",
    0x00100010: "name",
    0x00100020: "id",
    0x00100030: "birth",
    0x00100040: "sex",
    0x0020000D: "study_uid",
}
STOP_TAG = 0x0020000E  # dung doc sau Series Instance UID (da co du thong tin)

# VR co do dai 4 byte (explicit VR)
LONG_VRS = {b"OB", b"OD", b"OF", b"OL", b"OV", b"OW", b"SQ", b"SV", b"UC", b"UN", b"UR", b"UT", b"UV"}

CHARSET_MAP = {
    "": "ascii",
    "ISO_IR 6": "ascii",
    "ISO 2022 IR 6": "ascii",
    "ISO_IR 100": "latin_1",
    "ISO 2022 IR 100": "latin_1",
    "ISO_IR 101": "iso8859_2",
    "ISO_IR 109": "iso8859_3",
    "ISO_IR 110": "iso8859_4",
    "ISO_IR 144": "iso8859_5",
    "ISO_IR 127": "iso8859_6",
    "ISO_IR 126": "iso8859_7",
    "ISO_IR 138": "iso8859_8",
    "ISO_IR 148": "iso8859_9",
    "ISO_IR 203": "iso8859_15",
    "ISO_IR 13": "shift_jis",
    "ISO_IR 166": "tis_620",
    "ISO_IR 192": "utf_8",
    "GB18030": "gb18030",
    "GBK": "gbk",
    "ISO 2022 IR 87": "iso2022_jp",
    "ISO 2022 IR 149": "euc_kr",
}

UNDEFINED = 0xFFFFFFFF


class DicomError(Exception):
    pass


class _Reader:
    def __init__(self, data, little=True, explicit=True):
        self.d = data
        self.p = 0
        self.little = little
        self.explicit = explicit

    def u16(self, b):
        return struct.unpack("<H" if self.little else ">H", b)[0]

    def u32(self, b):
        return struct.unpack("<I" if self.little else ">I", b)[0]

    def read_tag(self):
        if self.p + 8 > len(self.d):
            return None
        g = self.u16(self.d[self.p:self.p + 2])
        e = self.u16(self.d[self.p + 2:self.p + 4])
        return (g << 16) | e

    def element(self):
        """Tra ve (tag, vr, length, value_offset) va dat con tro sau header."""
        d, p = self.d, self.p
        tag = self.read_tag()
        if tag is None:
            return None
        p += 4
        # Item / delimiter luon la implicit
        if tag in (0xFFFEE000, 0xFFFEE00D, 0xFFFEE0DD):
            length = self.u32(d[p:p + 4])
            self.p = p + 4
            return tag, None, length, self.p
        if self.explicit:
            vr = d[p:p + 2]
            if len(vr) == 2 and vr.isalpha() and vr.isupper():
                if vr in LONG_VRS:
                    length = self.u32(d[p + 4:p + 8])
                    self.p = p + 8
                else:
                    length = self.u16(d[p + 2:p + 4])
                    self.p = p + 4
                return tag, vr, length, self.p
        length = self.u32(d[p:p + 4])
        self.p = p + 4
        return tag, None, length, self.p

    def skip_undefined(self):
        """Bo qua noi dung co do dai khong xac dinh (sequence / item)."""
        depth = 1
        while depth > 0:
            el = self.element()
            if el is None:
                raise DicomError("File cut")
            tag, vr, length, off = el
            if tag in (0xFFFEE00D, 0xFFFEE0DD):
                depth -= 1
                continue
            if length == UNDEFINED:
                depth += 1
                continue
            self.p = off + length


def _decode(raw, charset):
    raw = raw.rstrip(b"\x00 ")
    if not raw:
        return ""
    cs = (charset or "").split("\\")
    first = cs[0].strip().upper() if cs else ""
    last = cs[-1].strip().upper() if cs else ""
    enc = CHARSET_MAP.get(last) or CHARSET_MAP.get(first) or "latin_1"
    # Nhieu may o VN ghi UTF-8 nhung khai bao sai la ISO_IR 100 -> uu tien UTF-8 neu hop le
    if any(b > 0x7F for b in raw):
        try:
            return raw.decode("utf_8")
        except UnicodeDecodeError:
            pass
    try:
        return raw.decode(enc)
    except (UnicodeDecodeError, LookupError):
        return raw.decode("latin_1", errors="replace")


CHUNK = 2 * 1024 * 1024  # chi doc 2MB dau (header), khong doc ca anh


def read_dicom_header(path):
    """Doc cac thong tin benh nhan/ca chup tu 1 file DICOM. Tra ve dict hoac nem DicomError."""
    with open(path, "rb") as f:
        head = f.read(132)
        if len(head) == 132 and head[128:132] == b"DICM":
            has_meta = True
            data = f.read(CHUNK)
        else:
            # Khong co preamble -> thu doc dang implicit VR little endian
            if head[:2] not in (b"\x02\x00", b"\x08\x00", b"\x10\x00", b"\x18\x00", b"\x20\x00"):
                raise DicomError("Khong phai DICOM")
            has_meta = head[:2] == b"\x02\x00"
            f.seek(0)
            data = f.read(CHUNK)
        truncated = bool(f.read(1))
        try:
            info = _parse_dicom(data, has_meta)
            if info.get("name") or info.get("id") or not truncated:
                return info
        except (DicomError, struct.error, IndexError, ValueError):
            if not truncated:
                raise
        # header qua lon -> doc toan bo file
        f.seek(132 if has_meta and head[128:132] == b"DICM" else 0)
        return _parse_dicom(f.read(), has_meta)


def _parse_dicom(data, has_meta):
    ts = "1.2.840.10008.1.2.1"  # mac dinh explicit LE
    pos = 0
    if has_meta:
        r = _Reader(data, True, True)
        while True:
            tag = r.read_tag()
            if tag is None or (tag >> 16) != 0x0002:
                break
            t, vr, length, off = r.element()
            if t == 0x00020010:
                ts = data[off:off + length].rstrip(b"\x00 ").decode("ascii", "ignore")
            r.p = off + length
        pos = r.p
    else:
        ts = "1.2.840.10008.1.2"

    body = data[pos:]
    if ts == "1.2.840.10008.1.2.1.99":  # Deflated
        try:
            body = zlib.decompressobj(-15).decompress(body)
        except zlib.error:
            raise DicomError("Loi giai nen")
    little = ts != "1.2.840.10008.1.2.2"
    explicit = ts != "1.2.840.10008.1.2"

    r = _Reader(body, little, explicit)
    raw = {}
    while True:
        el = r.element()
        if el is None:
            break
        tag, vr, length, off = el
        if tag >= STOP_TAG or tag == 0x7FE00010:
            break
        if length == UNDEFINED:
            r.skip_undefined()
            continue
        if tag in WANTED_TAGS:
            raw[WANTED_TAGS[tag]] = body[off:off + length]
        r.p = off + length
        if r.p > len(body):
            break

    if "name" not in raw and "id" not in raw and "study_uid" not in raw:
        raise DicomError("Khong co thong tin benh nhan")

    charset = raw.get("charset", b"").decode("ascii", "ignore").strip("\x00 ")
    info = {}
    for k, v in raw.items():
        if k == "charset":
            continue
        info[k] = _decode(v, charset) if k in ("name", "study_desc") else v.decode("ascii", "ignore").strip("\x00 ")
    info["charset"] = charset
    info["name"] = format_person_name(info.get("name", ""))
    return info


def format_person_name(pn):
    """'NGUYEN^VAN^A=...' -> 'NGUYEN VAN A'"""
    pn = pn.split("=")[0]
    pn = pn.replace("^", " ")
    return re.sub(r"\s+", " ", pn).strip()


# ----------------------------------------------------------------------------
#  Quet thu muc & tao ten moi
# ----------------------------------------------------------------------------

UID_LIKE = re.compile(r"^[\d.\-_ ]+$")
INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}

TEMPLATES = [
    "{name}",
    "{name}_{id}",
    "{name}_{date}",
    "{name}_{id}_{date}",
    "{date}_{name}",
    "{name}_{date}_{modality}",
]


def strip_accents(s):
    s = s.replace("Đ", "D").replace("đ", "d")
    s = unicodedata.normalize("NFD", s)
    return "".join(c for c in s if unicodedata.category(c) != "Mn")


def safe_folder_name(s):
    s = INVALID_CHARS.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip().rstrip(". ")
    s = re.sub(r"_+", "_", s).strip("_ ")
    if s.upper().split(".")[0] in RESERVED:
        s = "_" + s
    return s[:150]


def _fmt_date(d):
    if len(d) == 8 and d.isdigit():
        return f"{d[0:4]}-{d[4:6]}-{d[6:8]}"
    return d


def build_name(info, template, no_accents=False):
    vals = {
        "name": info.get("name", "") or "KHONG_TEN",
        "id": info.get("id", ""),
        "date": _fmt_date(info.get("study_date", "")),
        "birth": _fmt_date(info.get("birth", "")),
        "modality": "-".join(info.get("modalities", [])) or info.get("modality", ""),
        "desc": info.get("study_desc", ""),
        "sex": info.get("sex", ""),
    }
    try:
        name = template.format(**vals)
    except (KeyError, ValueError, IndexError):
        name = vals["name"]
    if no_accents:
        name = strip_accents(name)
    # don dep '_' thua khi truong trong
    name = re.sub(r"_+", "_", name).strip("_ ")
    return safe_folder_name(name) or "KHONG_TEN"


SKIP_EXT = (".txt", ".csv", ".xml", ".jpg", ".jpeg", ".png", ".bmp", ".gif", ".pdf", ".exe", ".dll", ".ini",
            ".log", ".zip", ".rar", ".7z", ".html", ".htm", ".js", ".css", ".inf", ".bat", ".py", ".doc",
            ".docx", ".xls", ".xlsx", ".mp4", ".avi", ".db", ".lnk", ".json")


def _is_candidate(fn):
    low = fn.lower()
    return not low.endswith(SKIP_EXT) and fn.upper() != "DICOMDIR" and not fn.startswith(".")


def _key(info):
    return (info.get("id", "").strip().upper(), info.get("name", "").strip().upper())


def _sample_dir(dirpath, files):
    """Doc mau 3 file (dau/giua/cuoi) trong 1 thu muc. Tra ve list info hop le."""
    if not files:
        return []
    n = len(files)
    order = sorted({0, n // 2, n - 1})
    infos = []
    for i in order:
        try:
            infos.append(read_dicom_header(os.path.join(dirpath, files[i])))
        except (DicomError, OSError, struct.error, IndexError, ValueError):
            pass
    if not infos:
        # co the file dau/cuoi khong phai DICOM -> thu them vai file
        for fn in files[1:15]:
            try:
                infos.append(read_dicom_header(os.path.join(dirpath, fn)))
                break
            except (DicomError, OSError, struct.error, IndexError, ValueError):
                continue
    return infos


def _new_agg():
    return {"keys": set(), "names": set(), "count": 0, "dates": set(), "mods": set(),
            "studies": set(), "first": None, "series_dirs": 0}


def _merge(a, b):
    a["keys"] |= b["keys"]
    a["names"] |= b["names"]
    a["count"] += b["count"]
    a["dates"] |= b["dates"]
    a["mods"] |= b["mods"]
    a["studies"] |= b["studies"]
    a["series_dirs"] += b["series_dirs"]
    if a["first"] is None:
        a["first"] = b["first"]


def analyze_tree(root, only_numeric=True, progress=None):
    """Quet TOAN BO cay thu muc ben duoi 'root' (moi cap), nhom anh theo benh nhan,
    va tim ra thu muc 'cap benh nhan' can doi ten:
      = thu muc cao nhat ma toan bo ben trong chi thuoc 1 benh nhan.
    Vi du ho tro:
      Me/1.2.840.../*.dcm                      (1 cap)
      Me/1.2.840.../{CT, PET, 1.2.3, ...}/*.dcm (thu muc BN co 3-4 thu muc con)
      Me/20190105/{1.2.840..., 1.2.840...}/...  (them cap ngay)
    Tra ve list item."""
    root = os.path.abspath(root)
    walk = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "$")) and d != "System Volume Information")
        walk.append((dirpath, list(dirnames), sorted(f for f in filenames if _is_candidate(f))))
    total = len(walk)

    own = {}
    children = {}
    for k, (dirpath, dirnames, files) in enumerate(walk):
        children[dirpath] = [os.path.join(dirpath, d) for d in dirnames]
        a = _new_agg()
        infos = _sample_dir(dirpath, files)
        if infos:
            a["count"] = len(files)
            a["series_dirs"] = 1
            a["first"] = infos[0]
            for i in infos:
                a["keys"].add(_key(i))
                a["names"].add(i.get("name", ""))
                if i.get("study_date"):
                    a["dates"].add(i["study_date"])
                if i.get("modality"):
                    a["mods"].add(i["modality"])
                if i.get("study_uid"):
                    a["studies"].add(i["study_uid"])
        own[dirpath] = a
        if progress:
            progress(k + 1, total)

    # tong hop tu duoi len
    sub = {}
    for dirpath, _, _ in reversed(walk):
        a = _new_agg()
        _merge(a, own[dirpath])
        for c in children[dirpath]:
            if c in sub:
                _merge(a, sub[c])
        sub[dirpath] = a

    def is_num(p):
        return bool(UID_LIKE.match(os.path.basename(p)))

    def dicom_children(d):
        return [c for c in children[d] if sub.get(c) and sub[c]["count"]]

    def make_item(d, a, warn="", blocked=False):
        info = dict(a["first"] or {})
        info["modalities"] = sorted(a["mods"])
        info["study_dates"] = sorted(a["dates"])
        if a["dates"]:
            info["study_date"] = min(a["dates"])
        rel = os.path.relpath(d, root)
        rel = os.path.basename(root) if rel == "." else os.path.join(os.path.basename(root), rel)
        return {"path": d, "rel": rel, "info": info if a["first"] else None, "count": a["count"],
                "series": a["series_dirs"], "studies": len(a["studies"]), "subdirs": len(dicom_children(d)),
                "warn": warn, "blocked": blocked, "selected": not blocked and not warn and bool(a["first"])}

    def pick(d, is_root=False):
        a = sub[d]
        if not a["count"]:
            return []
        if len(a["keys"]) == 1:
            kids = dicom_children(d)
            if is_root and not own[d]["count"] and len(kids) == 1:
                # thu muc me chi boc 1 thu muc -> xet thu muc ben trong
                return pick(kids[0], is_root=True)
            if not only_numeric or is_num(d):
                return [make_item(d, a)]
            if is_root:
                res = []
                for c in kids:
                    res += pick(c)
                if res:
                    return res
            return [make_item(d, a, warn="Bỏ qua: tên không phải dạng số (có thể đã đổi tên)", blocked=True)]
        # nhieu benh nhan -> di sau xuong
        res = []
        if own[d]["count"]:
            o = own[d]
            res.append(make_item(d, o, warn="Thư mục chứa trực tiếp ảnh của nhiều BN: "
                                 + "; ".join(sorted(o["names"])), blocked=True)
                       if len(o["keys"]) > 1 else
                       make_item(d, o, warn="Có ảnh lẻ nằm cùng cấp với thư mục BN khác - không đổi tên", blocked=True))
        for c in children[d]:
            if c in sub:
                res += pick(c)
        return res

    return pick(root, is_root=True)


def plan_renames(items, template, no_accents=False):
    """items: list dict {path, info,...}. Gan 'new_name' va xu ly trung ten."""
    used = {}
    for it in items:
        if not it.get("info") or it.get("blocked"):
            it["new_name"] = ""
            continue
        parent = os.path.dirname(it["path"])
        base = build_name(it["info"], template, no_accents)
        # neu trung, them ngay chup, roi them so thu tu
        key = (parent, base.lower())
        cand = base
        if key in used or _exists_other(parent, cand, it["path"]):
            date = _fmt_date(it["info"].get("study_date", ""))
            if date and date not in base:
                cand = safe_folder_name(f"{base}_{date}")
            k = 2
            final = cand
            while (parent, final.lower()) in used or _exists_other(parent, final, it["path"]):
                final = f"{cand}_{k}"
                k += 1
            cand = final
        used[(parent, cand.lower())] = True
        it["new_name"] = cand
    return items


def _exists_other(parent, name, current_path):
    p = os.path.join(parent, name)
    return os.path.exists(p) and os.path.normcase(os.path.abspath(p)) != os.path.normcase(os.path.abspath(current_path))


def apply_renames(items, log_dir):
    """Doi ten that su. Ghi file log CSV de hoan tac. Tra ve (so_ok, so_loi, duong_dan_log)."""
    ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(log_dir, f"dicom_rename_log_{ts}.csv")
    k = 2
    while os.path.exists(log_path):
        log_path = os.path.join(log_dir, f"dicom_rename_log_{ts}_{k}.csv")
        k += 1
    ok = err = 0
    with open(log_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["thoi_gian", "duong_dan_cu", "duong_dan_moi", "ten_benh_nhan", "ma_benh_nhan", "ngay_chup", "ket_qua"])
        for it in items:
            if not it.get("selected", True) or not it.get("new_name"):
                continue
            old = it["path"]
            new = os.path.join(os.path.dirname(old), it["new_name"])
            if os.path.normcase(old) == os.path.normcase(new):
                it["status"] = "Giu nguyen"
                continue
            info = it.get("info") or {}
            try:
                if os.path.exists(new):
                    raise OSError("Thu muc dich da ton tai")
                os.rename(old, new)
                it["status"] = "Da doi ten"
                it["path"] = new
                ok += 1
                res = "OK"
            except OSError as ex:
                it["status"] = f"Loi: {ex}"
                err += 1
                res = f"LOI: {ex}"
            w.writerow([_dt.datetime.now().isoformat(timespec="seconds"), old, new,
                        info.get("name", ""), info.get("id", ""), info.get("study_date", ""), res])
    return ok, err, log_path


def log_dir_for(root, items):
    """Log luu o thu muc me; neu chinh thu muc me bi doi ten thi luu ra ngoai 1 cap."""
    root = os.path.abspath(root)
    if any(os.path.normcase(os.path.abspath(it["path"])) == os.path.normcase(root)
           and it.get("selected") and it.get("new_name") for it in items):
        return os.path.dirname(root)
    return root


def undo_from_log(log_path):
    ok = err = 0
    msgs = []
    with open(log_path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    for row in reversed(rows):
        if row.get("ket_qua") != "OK":
            continue
        old, new = row["duong_dan_cu"], row["duong_dan_moi"]
        try:
            if os.path.exists(old):
                raise OSError("ten cu da ton tai")
            os.rename(new, old)
            ok += 1
        except OSError as ex:
            err += 1
            msgs.append(f"{new}: {ex}")
    return ok, err, msgs


# ----------------------------------------------------------------------------
#  Che do dong lenh
# ----------------------------------------------------------------------------

def run_cli(argv):
    import argparse
    ap = argparse.ArgumentParser(description="Doi ten thu muc DICOM theo ten benh nhan")
    ap.add_argument("--cli", metavar="THU_MUC", help="Thu muc chua cac thu muc benh nhan")
    ap.add_argument("--apply", action="store_true", help="Thuc hien doi ten (mac dinh chi xem truoc)")
    ap.add_argument("--template", default="{name}", help="Mau ten, vd: {name}_{id}_{date}")
    ap.add_argument("--no-accents", action="store_true", help="Bo dau tieng Viet")
    ap.add_argument("--all", action="store_true", help="Xet ca thu muc khong phai dang so/UID")
    ap.add_argument("--undo", metavar="LOG_CSV", help="Hoan tac theo file log")
    a = ap.parse_args(argv)

    if a.undo:
        ok, err, msgs = undo_from_log(a.undo)
        print(f"Hoan tac: {ok} thanh cong, {err} loi")
        for m in msgs:
            print("  ", m)
        return

    root = os.path.abspath(a.cli)
    items = analyze_tree(root, not a.all)
    plan_renames(items, a.template, a.no_accents)
    for it in items:
        i = it["info"] or {}
        print(f"{it['rel']}\n   -> {it['new_name'] or '(bo qua)'}   "
              f"[{i.get('id','')}, {', '.join(i.get('study_dates', []))}, {it['subdirs']} thu muc con, "
              f"{it['count']} file] {it['warn']}")
    if a.apply:
        ok, err, log = apply_renames(items, log_dir_for(root, items))
        print(f"\nDa doi ten {ok} thu muc, {err} loi. Log: {log}")
    else:
        print("\n(Xem truoc - them --apply de doi ten that)")


# ----------------------------------------------------------------------------
#  Giao dien (tkinter)
# ----------------------------------------------------------------------------

def run_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    if sys.platform == "win32":
        try:  # chu net tren man hinh do phan giai cao
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    root.title(f"{APP_NAME} {APP_VERSION} - Doi ten thu muc DICOM theo ten benh nhan")
    root.geometry("1180x640")
    root.minsize(900, 450)
    style = ttk.Style()
    if "vista" in style.theme_names():
        style.theme_use("vista")
    style.configure("Treeview", rowheight=24)

    state = {"items": [], "root": "", "last_log": ""}

    # --- Thanh tren
    top = ttk.Frame(root, padding=8)
    top.pack(fill="x")
    ttk.Label(top, text="Thư mục dữ liệu:").grid(row=0, column=0, sticky="w")
    folder_var = tk.StringVar()
    ttk.Entry(top, textvariable=folder_var).grid(row=0, column=1, sticky="ew", padx=5)
    top.columnconfigure(1, weight=1)

    def browse():
        d = filedialog.askdirectory(title="Chọn thư mục chứa các thư mục bệnh nhân")
        if d:
            folder_var.set(os.path.normpath(d))
            start_scan()

    ttk.Button(top, text="Chọn thư mục...", command=browse).grid(row=0, column=2)
    ttk.Button(top, text="Quét", command=lambda: start_scan()).grid(row=0, column=3, padx=(5, 0))

    opt = ttk.Frame(root, padding=(8, 0, 8, 6))
    opt.pack(fill="x")
    ttk.Label(opt, text="Mẫu tên mới:").pack(side="left")
    tpl_var = tk.StringVar(value=TEMPLATES[0])
    tpl = ttk.Combobox(opt, textvariable=tpl_var, values=TEMPLATES, width=28)
    tpl.pack(side="left", padx=5)
    ttk.Label(opt, text="({name}=tên BN, {id}=mã BN, {date}=ngày chụp, {birth}=ngày sinh, {modality}=CT/PT...)",
              foreground="#666").pack(side="left")
    acc_var = tk.BooleanVar(value=False)
    uid_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(opt, text="Bỏ dấu tiếng Việt", variable=acc_var, command=lambda: replan()).pack(side="right")
    ttk.Checkbutton(opt, text="Chỉ thư mục tên dạng số", variable=uid_var).pack(side="right", padx=10)
    tpl.bind("<<ComboboxSelected>>", lambda e: replan())
    tpl.bind("<KeyRelease>", lambda e: replan())

    # --- Bang
    mid = ttk.Frame(root, padding=(8, 0))
    mid.pack(fill="both", expand=True)
    cols = ("chk", "old", "new", "name", "id", "date", "mod", "sub", "count", "status")
    heads = ("✓", "Thư mục hiện tại", "Tên mới", "Tên bệnh nhân", "Mã BN", "Ngày chụp", "Loại",
             "TM con", "Số file", "Trạng thái")
    widths = (32, 300, 230, 170, 95, 90, 60, 55, 60, 220)
    tree = ttk.Treeview(mid, columns=cols, show="headings", selectmode="extended")
    for c, h, w in zip(cols, heads, widths):
        tree.heading(c, text=h)
        tree.column(c, width=w, anchor="center" if c in ("chk", "date", "count", "mod", "sub") else "w",
                    stretch=c in ("old", "new", "status"))
    vs = ttk.Scrollbar(mid, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=vs.set)
    tree.pack(side="left", fill="both", expand=True)
    vs.pack(side="right", fill="y")
    tree.tag_configure("warn", background="#fff3cd")
    tree.tag_configure("err", background="#f8d7da")
    tree.tag_configure("done", background="#d4edda")
    tree.tag_configure("off", foreground="#999")

    # --- Duoi
    bot = ttk.Frame(root, padding=8)
    bot.pack(fill="x")
    status_var = tk.StringVar(value="Chọn thư mục mẹ (có thể chứa nhiều cấp thư mục con) rồi bấm Quét.")
    prog = ttk.Progressbar(bot, length=200, mode="determinate")
    prog.pack(side="left")
    ttk.Label(bot, textvariable=status_var).pack(side="left", padx=8)
    btn_undo = ttk.Button(bot, text="Hoàn tác lần trước", command=lambda: do_undo())
    btn_undo.pack(side="right")
    btn_apply = ttk.Button(bot, text="ĐỔI TÊN", command=lambda: do_apply())
    btn_apply.pack(side="right", padx=6)
    ttk.Button(bot, text="Bỏ chọn tất cả", command=lambda: set_all(False)).pack(side="right")
    ttk.Button(bot, text="Chọn tất cả", command=lambda: set_all(True)).pack(side="right", padx=6)

    def refresh():
        tree.delete(*tree.get_children())
        for i, it in enumerate(state["items"]):
            info = it.get("info") or {}
            st = it.get("status") or it.get("warn") or ("" if info else "Không đọc được DICOM")
            tags = []
            if it.get("status", "").startswith("Đã"):
                tags.append("done")
            elif it.get("blocked") and info:
                tags.append("warn")
            elif not info or it.get("status", "").startswith("Lỗi"):
                tags.append("err")
            elif it.get("warn"):
                tags.append("warn")
            if not it.get("selected"):
                tags.append("off")
            tree.insert("", "end", iid=str(i), tags=tags, values=(
                "☑" if it.get("selected") else "☐",
                it.get("rel") or os.path.basename(it["path"]),
                it.get("new_name", ""),
                info.get("name", ""),
                info.get("id", ""),
                ", ".join(_fmt_date(x) for x in info.get("study_dates", [])) or _fmt_date(info.get("study_date", "")),
                "-".join(info.get("modalities", [])),
                it.get("subdirs", 0),
                it.get("count", 0),
                st,
            ))
        sel = sum(1 for it in state["items"] if it.get("selected"))
        btn_apply.configure(text=f"ĐỔI TÊN ({sel})")

    def replan():
        if state["items"]:
            for it in state["items"]:
                if not it.get("manual"):
                    it.pop("new_name", None)
            manual = {id(it): it["new_name"] for it in state["items"] if it.get("manual")}
            plan_renames(state["items"], tpl_var.get() or "{name}", acc_var.get())
            for it in state["items"]:
                if id(it) in manual:
                    it["new_name"] = manual[id(it)]
            refresh()

    def set_all(v):
        for it in state["items"]:
            if it.get("info") and not it.get("blocked") and not it.get("status", "").startswith("Đã"):
                it["selected"] = v
        refresh()

    def on_click(event):
        if tree.identify_region(event.x, event.y) != "cell":
            return
        col = tree.identify_column(event.x)
        row = tree.identify_row(event.y)
        if not row:
            return
        it = state["items"][int(row)]
        if col == "#1" and it.get("info") and not it.get("blocked"):
            it["selected"] = not it.get("selected")
            refresh()

    def on_double(event):
        row = tree.identify_row(event.y)
        col = tree.identify_column(event.x)
        if not row or col != "#3":
            return
        it = state["items"][int(row)]
        if it.get("blocked") or not it.get("info"):
            return
        box = tree.bbox(row, col)
        if not box:
            return
        x, y, w, h = box
        e = ttk.Entry(tree)
        e.insert(0, it.get("new_name", ""))
        e.place(x=x, y=y, width=w, height=h)
        e.focus_set()
        e.select_range(0, "end")

        def save(_=None):
            v = safe_folder_name(e.get())
            if v:
                it["new_name"] = v
                it["manual"] = True
            e.destroy()
            refresh()

        e.bind("<Return>", save)
        e.bind("<FocusOut>", save)
        e.bind("<Escape>", lambda _: e.destroy())

    tree.bind("<Button-1>", on_click)
    tree.bind("<Double-1>", on_double)

    def start_scan():
        d = folder_var.get().strip().strip('"')
        if not d or not os.path.isdir(d):
            messagebox.showwarning(APP_NAME, "Vui lòng chọn một thư mục hợp lệ.")
            return
        state["root"] = os.path.abspath(d)
        state["items"] = []
        prog.configure(maximum=1, value=0)
        status_var.set("Đang quét toàn bộ các thư mục con...")
        refresh()
        only_num = uid_var.get()

        def worker():
            def prg(k, total):
                if k == total or k % 5 == 0:
                    root.after(0, lambda: (prog.configure(maximum=total, value=k),
                                           status_var.set(f"Đang quét thư mục {k}/{total}...")))
            try:
                res = analyze_tree(d, only_num, prg)
                root.after(0, lambda: done(res))
            except Exception as ex:  # an toan
                msg = str(ex)
                root.after(0, lambda m=msg: (status_var.set("Lỗi khi quét"), messagebox.showerror(APP_NAME, m)))

        def done(res):
            state["items"] = res
            plan_renames(res, tpl_var.get() or "{name}", acc_var.get())
            if not res:
                status_var.set("Không tìm thấy file DICOM nào trong thư mục đã chọn.")
                refresh()
                messagebox.showinfo(APP_NAME, "Không tìm thấy file DICOM nào trong thư mục đã chọn.")
                return
            ok = sum(1 for r in res if r.get("selected"))
            status_var.set(f"Tìm thấy {len(res)} thư mục bệnh nhân, {ok} thư mục sẽ được đổi tên. Kiểm tra cột "
                           f"'Tên mới' (nháy đúp để sửa, bấm ô ✓ để bỏ chọn) rồi bấm ĐỔI TÊN.")
            refresh()

        threading.Thread(target=worker, daemon=True).start()

    def do_apply():
        sel = [it for it in state["items"] if it.get("selected") and it.get("new_name")]
        if not sel:
            messagebox.showinfo(APP_NAME, "Chưa có thư mục nào được chọn.")
            return
        if not messagebox.askyesno(APP_NAME, f"Đổi tên {len(sel)} thư mục?\n\n"
                                   "Một file log (.csv) sẽ được lưu để có thể hoàn tác."):
            return
        log_dir = log_dir_for(state["root"], state["items"])
        old_root = state["root"]
        try:
            ok, err, log = apply_renames(state["items"], log_dir)
        except OSError as ex:
            messagebox.showerror(APP_NAME, f"Không ghi được file log: {ex}")
            return
        for it in state["items"]:
            s = it.get("status", "")
            if s == "Da doi ten":
                it["status"] = "Đã đổi tên"
                it["selected"] = False
            elif s.startswith("Loi"):
                it["status"] = "Lỗi" + s[3:]
            elif s == "Giu nguyen":
                it["status"] = "Giữ nguyên"
            if it.get("status") == "Đã đổi tên" and os.path.dirname(it["path"]) == os.path.dirname(old_root) \
                    and not os.path.exists(old_root):
                # chinh thu muc da chon bi doi ten
                state["root"] = it["path"]
                folder_var.set(it["path"])
        state["last_log"] = log
        refresh()
        status_var.set(f"Đã đổi tên {ok} thư mục, {err} lỗi. Log: {log}")
        messagebox.showinfo(APP_NAME, f"Hoàn tất: {ok} thành công, {err} lỗi.\n\nFile log:\n{log}")

    def do_undo():
        log = state.get("last_log")
        if not log or not os.path.exists(log):
            log = filedialog.askopenfilename(title="Chọn file log để hoàn tác",
                                             initialdir=state.get("root") or None,
                                             filetypes=[("Log đổi tên", "dicom_rename_log_*.csv"), ("CSV", "*.csv")])
        if not log:
            return
        if not messagebox.askyesno(APP_NAME, f"Hoàn tác các thay đổi trong:\n{log}?"):
            return
        ok, err, msgs = undo_from_log(log)
        messagebox.showinfo(APP_NAME, f"Đã khôi phục {ok} thư mục, {err} lỗi." + ("\n\n" + "\n".join(msgs[:10]) if msgs else ""))
        state["last_log"] = ""
        # neu thu muc dang chon da bi doi ten -> tro lai ten cu
        try:
            with open(log, newline="", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    if os.path.normcase(row["duong_dan_moi"]) == os.path.normcase(folder_var.get()):
                        folder_var.set(row["duong_dan_cu"])
        except (OSError, KeyError):
            pass
        start_scan_safe()

    def start_scan_safe():
        if os.path.isdir(folder_var.get()):
            start_scan()

    if len(sys.argv) > 1 and os.path.isdir(sys.argv[1]):
        folder_var.set(sys.argv[1])
        root.after(200, start_scan)

    root.mainloop()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("--cli", "--undo", "-h", "--help"):
        run_cli(sys.argv[1:])
    else:
        run_gui()