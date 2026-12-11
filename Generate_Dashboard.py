"""
Generate_Dashboard.py
=====================
Master Automated Pipeline for DH Khargone Adverse Outcome Feedback System.

Features:
1. Dynamic input file detection (Data/ or root directory).
2. Auto-indexing and caching of full ANC & HRP registries (16,000+ records).
3. Whitespace-tolerant column mapping and smart empty-row filtering.
4. Triangulation of village/subcentre/block with Location Hierarchy and Frontline Workers (ANM, CHO, ASHA).
5. Clinical categorization and Perinatal/Maternal outcome normalization.
6. Generation of `bmo_dashboard_data.json`.
7. Direct HTML embedding into `BMO_Adverse_Outcome_Dashboard.html` so the dashboard is ALWAYS up-to-date.
8. Auto-execution of `generate_styled_excel.py` for multi-tab styled Excel reports.
"""

import os
import sys
import json
import re
import glob
import pickle
import time
import subprocess
import pandas as pd
import numpy as np

print("=" * 60)
print("  DH KHARGONE - ADVERSE OUTCOME FEEDBACK GENERATOR")
print("=" * 60)

BASE = os.path.dirname(os.path.abspath(__file__))

# ─────────────────────────────────────────────────────────────
# 0. HELPER UTILITIES
# ─────────────────────────────────────────────────────────────
def clean_val(val, default=""):
    if val is None or pd.isna(val):
        return default
    s = str(val).strip()
    s = re.sub(r"\.0$", "", s)
    if s.lower() in ["", "nan", "none", "null", "nat", "direct entry", "register at subcenter", "no facility found", "na"]:
        return default
    return s

def clean_phone(val):
    if pd.isna(val): return ""
    s = re.sub(r"\.0$", "", str(val).strip())
    digits = re.sub(r"\D", "", s)
    if len(digits) >= 10:
        return digits[-10:]
    return digits if digits else ""

def parse_date_safe(val):
    if val is None or pd.isna(val):
        return None
    s = str(val).strip()
    if s.lower() in ["", "nan", "none", "nat", "null", "-"]:
        return None
    try:
        # Handle ISO YYYY-MM-DD unambiguously without dayfirst inversion
        if re.match(r"^\d{4}-\d{2}-\d{2}", s):
            return pd.to_datetime(s, yearfirst=True)
        return pd.to_datetime(s, dayfirst=True)
    except Exception:
        return None

def format_date_safe(val, default="-"):
    dt = parse_date_safe(val)
    if dt is not None:
        return dt.strftime("%d-%m-%Y")
    s = clean_val(val, "")
    return s if s else default

def get_col_val(row, *candidates):
    if not row:
        return None
    for cand in candidates:
        if cand in row:
            return row.get(cand)
    norm_targets = {re.sub(r"\s+", " ", c).strip().lower() for c in candidates}
    for k, v in row.items():
        if re.sub(r"\s+", " ", str(k)).strip().lower() in norm_targets:
            return v
    return None

def is_name_compatible(adv_name, reg_name, adv_mp="", reg_mp=""):
    if adv_mp and reg_mp:
        a_dig = re.sub(r"\D", "", str(adv_mp))
        r_dig = re.sub(r"\D", "", str(reg_mp))
        if len(a_dig) >= 8 and len(r_dig) >= 8 and a_dig[-6:] == r_dig[-6:]:
            return True
    a_toks = [t for t in re.split(r"[^a-z]+", str(adv_name).lower()) if len(t) >= 3 and t not in {"bai", "smt", "kumari", "devi"}]
    r_toks = [t for t in re.split(r"[^a-z]+", str(reg_name).lower()) if len(t) >= 3 and t not in {"bai", "smt", "kumari", "devi"}]
    if not a_toks or not r_toks:
        return False
    a_first, r_first = a_toks[0], r_toks[0]
    if a_first == r_first or a_first[:4] == r_first[:4]:
        return True
    return any(t in r_toks for t in a_toks)

def norm_str(s):
    if not s or pd.isna(s): return ""
    s = str(s).lower()
    s = re.sub(r"^(shc|phc|chc)\s+", "", s)
    s = re.sub(r"\s+new\d*$", "", s)
    s = re.sub(r"\s+new$", "", s)
    s = re.sub(r"[^a-z0-9]", "", s)
    return s

def norm_name(s):
    if not s or pd.isna(s): return ""
    s = str(s).lower()
    s = re.sub(r"\b(dr|smt|ku|ms|mr)\b", "", s)
    s = re.sub(r"[^a-z]", "", s)
    return s

def clean_village(v):
    if not v or pd.isna(v): return ""
    s = str(v).strip()
    s = re.sub(r"\s*\([^)]*\)\*?", "", s).strip()
    return s

def find_file(patterns):
    all_matches = []
    for pat in patterns:
        all_matches.extend(glob.glob(os.path.join(BASE, pat)))
    if all_matches:
        unique_matches = list(dict.fromkeys(all_matches))
        unique_matches.sort(key=os.path.getmtime, reverse=True)
        return unique_matches[0]
    return None

def inspect_anmol_report(filepath, default_skiprows):
    """Detect header row and report metadata (e.g., EDD based vs LMP based) safely."""
    import openpyxl
    header_row_idx = default_skiprows
    report_meta = {}
    try:
        wb = openpyxl.load_workbook(filepath, read_only=True, data_only=True)
        ws = wb[wb.sheetnames[0]]
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i > 20:
                break
            vals = [str(v).strip() for v in row if v is not None and str(v).strip() != ""]
            if len(vals) >= 2 and vals[0].rstrip(":").strip().lower() in {
                "report", "report generated on", "report type", "from date", "to date", "generated date"
            }:
                report_meta[vals[0].rstrip(":").strip()] = vals[1]
            lower_vals = [v.lower() for v in vals]
            if any(v in {"s.no", "sno", "sr no", "sr.no"} for v in lower_vals) and "mp id" in lower_vals:
                header_row_idx = i
                break
        wb.close()
    except Exception:
        pass
    return header_row_idx, report_meta

def read_anmol_report(filepath, default_skiprows):
    skiprows, meta = inspect_anmol_report(filepath, default_skiprows)
    df = pd.read_excel(
        filepath,
        skiprows=skiprows,
        dtype={"MP ID": str, "Mobile Number": str, "Alternate Mobile Number": str}
    )
    # Strip trailing tabs/newlines/spaces while guaranteeing unique column names
    seen_cols = {}
    cleaned_cols = []
    for c in df.columns:
        col_clean = re.sub(r"[\t\r\n]+", " ", str(c)).strip()
        if col_clean in seen_cols:
            seen_cols[col_clean] += 1
            col_clean = f"{col_clean}__dup{seen_cols[col_clean]}"
        else:
            seen_cols[col_clean] = 0
        cleaned_cols.append(col_clean)
    df.columns = cleaned_cols
    # Drop blank/footer rows without MP ID or Name
    if "MP ID" in df.columns and "Name of Pregnant Woman" in df.columns:
        valid_mask = df["MP ID"].notna() | df["Name of Pregnant Woman"].notna()
        df = df[valid_mask].copy()
    return df, meta, skiprows

# ─────────────────────────────────────────────────────────────
# 1. LOAD & NORMALIZE ADVERSE OUTCOME LINELIST
# ─────────────────────────────────────────────────────────────
adv_path = find_file(["Data/*Adverse*.xlsx", "*Adverse*.xlsx", "Data/Adverse outcome linelist.xlsx"])
if not adv_path:
    print("ERROR: Could not find Adverse outcome linelist Excel file in Data/ or current folder!")
    sys.exit(1)

print(f"\n[1/5] Loading Adverse Outcome Linelist from: {os.path.basename(adv_path)}")
df_raw = pd.read_excel(adv_path).dropna(how="all")

# Normalize column names for flexible matching
col_map = {}
for c in df_raw.columns:
    clean_c = re.sub(r"\s+", " ", str(c)).strip().lower()
    if "sr" in clean_c and "no" in clean_c:
        col_map[c] = "Sr No"
    elif "mp" in clean_c and "id" in clean_c:
        col_map[c] = "MPID"
    elif "admission" in clean_c and "date" in clean_c:
        col_map[c] = "Admission date"
    elif "patient" in clean_c and "name" in clean_c:
        col_map[c] = "Patient Name"
    elif "address" in clean_c:
        col_map[c] = "Address"
    elif "vill" in clean_c:
        col_map[c] = "village"
    elif "sub" in clean_c and "centre" in clean_c:
        col_map[c] = "Referred from"
    elif "refer" in clean_c or "reffered" in clean_c:
        col_map[c] = "Referred from"
    elif clean_c == "block":
        col_map[c] = "Block"
    elif "diagnos" in clean_c:
        col_map[c] = "Diagnosis"
    elif "mother" in clean_c and "status" in clean_c:
        col_map[c] = "Mother status"
    elif "baby" in clean_c and "status" in clean_c:
        col_map[c] = "Baby status"
    elif "sncu" in clean_c:
        col_map[c] = "Transfer of baby to sncu reason"
    elif "mob" in clean_c or "phone" in clean_c or "contact" in clean_c:
        col_map[c] = "mob num"

df_adv = df_raw.rename(columns=col_map).copy()

# Filter valid rows (must have Patient Name or Diagnosis or Address)
pname_col = "Patient Name" if "Patient Name" in df_adv.columns else df_adv.columns[3]
df_adv = df_adv[df_adv[pname_col].fillna("").astype(str).str.strip().ne("")].copy()

# Retain all valid adverse outcome cases from the linelist (no mild pre-eclampsia exclusion)
df_adv["Sr No"] = range(1, len(df_adv) + 1)
print(f"  Retained all {len(df_adv)} adverse outcome cases from linelist.")

df_adv["mp_clean"] = df_adv.get("MPID", pd.Series([""] * len(df_adv))).apply(clean_val)
df_adv["mob_clean"] = df_adv.get("mob num", pd.Series([""] * len(df_adv))).apply(clean_phone)

# Parse Admission Date & Month
def parse_adm_dates(row):
    dt = parse_date_safe(row.get("Admission date"))
    if dt is not None:
        return dt.strftime("%Y-%m-%d"), dt.strftime("%B %Y")
    return "2026-08-01", "August 2026"

df_adv[["adm_date", "adm_month"]] = df_adv.apply(parse_adm_dates, axis=1, result_type="expand")
print(f"  Processed {len(df_adv)} active adverse outcome records.")

def norm_block(blk):
    if not blk or pd.isna(blk): return ""
    b = str(blk).strip()
    bl = b.lower()
    if "jhirniya" in bl or "jhiranya" in bl: return "Jhiranya"
    if "gogawa" in bl or "gogaon" in bl: return "Gogaon"
    if "barwah" in bl or "barwaha" in bl: return "Barwaha"
    if "bhagwanpura" in bl: return "Bhagwanpura"
    if "bhikangaon" in bl or "bhikangao" in bl: return "Bhikangaon"
    if "kasrawad" in bl: return "Kasrawad"
    if "maheshwar" in bl: return "Maheshwar"
    if "segaon" in bl or "segao" in bl: return "Segaon"
    if "khargone" in bl or "oon" in bl: return "Khargone"
    return b

FACILITY_TO_BLOCK = {
    # Barwaha / Sanawad
    "CH BARWAHA": "Barwaha",
    "CH Barwaha": "Barwaha",
    "CH SANAVAD": "Barwaha",
    "CH Sanawad": "Barwaha",
    "CHC Bagod": "Barwaha",
    "CHC Sanawad": "Barwaha",
    "PHC Badud": "Barwaha",
    "PHC Balwada": "Barwaha",
    "PHC Bangerda": "Barwaha",
    "PHC Bedia": "Barwaha",
    "PHC Bediya": "Barwaha",
    "PHC Dhakalgaon": "Barwaha",
    "PHC Jethway": "Barwaha",
    "PHC Kanapur": "Barwaha",
    "PHC Katkut": "Barwaha",
    "PHC Mardana": "Barwaha",
    
    # Bhagwanpura
    "CHC Bhagwanpura": "Bhagwanpura",
    "PHC Bhagyapur": "Bhagwanpura",
    "PHC Devnaliya": "Bhagwanpura",
    "PHC Mandawkheda": "Bhagwanpura",
    "PHC Mohana": "Bhagwanpura",
    "PHC Mohna": "Bhagwanpura",
    "PHC Pipaljhopa": "Bhagwanpura",
    "PHC Sirvel": "Bhagwanpura",
    
    # Bhikangaon
    "CHC Bhikangaon": "Bhikangaon",
    "PHC Andad": "Bhikangaon",
    "PHC Bamnala": "Bhikangaon",
    "PHC Doudwa": "Bhikangaon",
    "PHC Goridiya": "Bhikangaon",
    "PHC Kaldha": "Bhikangaon",
    "PHC Rodiya": "Bhikangaon",
    "PHC Satwada": "Bhikangaon",
    
    # Gogaon
    "CHC Gogaon": "Gogaon",
    "CHC Gogawa": "Gogaon",
    "PHC Badgaon": "Gogaon",
    "PHC Behrampur": "Gogaon",
    "PHC Bistan": "Gogaon",
    "PHC Bisthan": "Gogaon",
    "PHC Kotha Khurd": "Gogaon",
    "PHC Nagziri": "Gogaon",
    "PHC Umarkhali": "Gogaon",
    
    # Jhiranya
    "CHC Jhiranya": "Jhiranya",
    "CHC Jhirnya": "Jhiranya",
    "PHC Helapadawa": "Jhiranya",
    "PHC Ratanpur": "Jhiranya",
    "PHC Rayalbeda": "Jhiranya",
    "PHC Shivna": "Jhiranya",
    
    # Kasrawad
    "CHC Kasrawad": "Kasrawad",
    "PHC Balakwada": "Kasrawad",
    "PHC Balsamud": "Kasrawad",
    "PHC Borawan": "Kasrawad",
    "PHC Khamkheda": "Kasrawad",
    "PHC MAGARKHEDI": "Kasrawad",
    "PHC Multhaan": "Kasrawad",
    "PHC Satkur": "Kasrawad",
    
    # Khargone
    "DH KHARGONE": "Khargone",
    "DH Khargone": "Khargone",
    "CHC Barud": "Khargone",
    "PHC Dongergaon": "Khargone",
    "PHC Ghegaon": "Khargone",
    "PHC Mengaon": "Khargone",
    "PHC Oon": "Khargone",
    "PHC Raibidpura": "Khargone",
    "PHC Temla": "Khargone",
    "UPHC Aurangpura": "Khargone",
    "UPHC Indira Nagar": "Khargone",
    "UPHC Khargone": "Khargone",
    "UPHC Sukhpuri": "Khargone",
    
    # Maheshwar
    "CHC Maheshwar": "Maheshwar",
    "CHC Mandleshwar": "Maheshwar",
    "PHC Ashapur": "Maheshwar",
    "PHC Bardiya": "Maheshwar",
    "PHC Choli": "Maheshwar",
    "PHC Dhargaon": "Maheshwar",
    "PHC Kakarda": "Maheshwar",
    "PHC Karhi": "Maheshwar",
    "PHC Kawdia": "Maheshwar",
    "PHC Nandra": "Maheshwar",
    "PHC Padliya": "Maheshwar",
    "PHC Padliya Khurd": "Maheshwar",
    "PHC Pipliya Bujurg": "Maheshwar",
    "PHC Somakhedi": "Maheshwar",
    
    # Segaon
    "CHC Segaon": "Segaon",
    "PHC Keli": "Segaon",
    "PHC Shrikhandi": "Segaon",
    
    # Out of District
    "CHC Thikri (Barwani)": "Out of District",
    "PHC Nagalwadi (Barwani)": "Out of District",
    "PHC Julwaniya (Barwani)": "Out of District",
}

def standardize_referral_facility(val):
    if not val or pd.isna(val) or str(val).strip().lower() in ["nan", "none", "null", "", "no", "direct entry", "blank"]:
        return "Direct DH Arrival (No Peripheral Referral)"
    s = str(val).lower().strip()
    s = re.sub(r"\b(pnc\s+day\s+\d+|refer|referral|transfer)\b", "", s).strip()
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return "Direct DH Arrival (No Peripheral Referral)"

    # Out of District
    if "thikri" in s: return "CHC Thikri (Barwani)"
    if "nagalwadi" in s: return "PHC Nagalwadi (Barwani)"
    if "julwaniya" in s: return "PHC Julwaniya (Barwani)"

    # Jhiranya
    if "jhirniya" in s or "jhiranya" in s or "jhirnya" in s: return "CHC Jhirnya"
    if "rayalbeda" in s: return "PHC Rayalbeda"

    # Bhagwanpura
    if "bhagwanpura" in s: return "CHC Bhagwanpura"
    if "sirvel" in s: return "PHC Sirvel"
    if "mandawkheda" in s or "mandwakheda" in s: return "PHC Mandawkheda"
    if "mohna" in s or "mohana" in s: return "PHC Mohana"

    # Barwaha / Sanawad
    if "sanawad" in s or "sanavad" in s: return "CH Sanawad"
    if "barwaha" in s: return "CH Barwaha"
    if "bagod" in s: return "CHC Bagod"
    if "badiya" in s or "bediya" in s or "bedia" in s: return "PHC Bedia"

    # Bhikangaon
    if "bhikangao" in s or "bhikangaon" in s: return "CHC Bhikangaon"
    if "bamnala" in s: return "PHC Bamnala"

    # Gogaon
    if "gogawa" in s or "gogaon" in s: return "CHC Gogawa"
    if "bistan" in s or "bisthan" in s: return "PHC Bisthan"

    # Kasrawad
    if "kasrawad" in s: return "CHC Kasrawad"
    if "balakwada" in s: return "PHC Balakwada"

    # Khargone
    if "barud" in s: return "CHC Barud"
    if "oon" in s: return "PHC Oon"
    if "dh" in s or "khargone" in s: return "DH Khargone"

    # Maheshwar
    if "mandleshwar" in s: return "CHC Mandleshwar"
    if "maheshwar" in s: return "CHC Maheshwar"
    if "padliya" in s: return "PHC Padliya Khurd"

    # Segaon
    if "segaon" in s or "segao" in s: return "CHC Segaon"
    if "keli" in s: return "PHC Keli"

    prefix = ""
    if "chc" in s:
        prefix = "CHC "
        s = s.replace("chc", "").strip()
    elif "phc" in s:
        prefix = "PHC "
        s = s.replace("phc", "").strip()
    elif "shc" in s:
        prefix = "SHC "
        s = s.replace("shc", "").strip()
    cleaned = prefix + s.title()
    return cleaned if cleaned.strip() else "Direct DH Arrival (No Peripheral Referral)"


# ─────────────────────────────────────────────────────────────
# 2. LOAD LOCATION HIERARCHY & PERSONNEL DIRECTORIES
# ─────────────────────────────────────────────────────────────
loc_path = find_file([
    "Resources/Location Hirarchy and HR.xlsx",
    "Resources/Location Hirarchy*.xlsx",
    "Resources/Location*.xlsx",
    "Location Hirarchy and HR.xlsx",
    "Location Hirarchy*.xlsx",
    "Location*.xlsx",
    "Data/Location*.xlsx"
])
if not loc_path:
    print("ERROR: Could not find Location Hierarchy file in Resources/ or current folder!")
    sys.exit(1)

print(f"\n[2/5] Loading Location Hierarchy & Personnel from: {os.path.basename(loc_path)}")
xl_loc = pd.ExcelFile(loc_path)
df_vill = xl_loc.parse("Village list", skiprows=1)
df_anm = xl_loc.parse("ANM", skiprows=2)
df_cho = xl_loc.parse("CHO", skiprows=2)

df_anm["Contact_clean"] = df_anm["Contact No"].apply(clean_phone)
df_cho["Contact_clean"] = df_cho["Contact No"].apply(clean_phone)

anm_by_sc = {}
for _, r in df_anm.iterrows():
    k = norm_str(r.get("Sub-Health Facility"))
    name = clean_val(r.get("ANM Name"))
    ph = r["Contact_clean"]
    sc = clean_val(r.get("Sub-Health Facility"))
    blk = norm_block(clean_val(r.get("Block Name")))
    if k and name:
        if k not in anm_by_sc or (not anm_by_sc[k]["phone"] and ph):
            anm_by_sc[k] = {"name": name, "phone": ph, "sc": sc, "blk": blk}

cho_by_sc = {}
for _, r in df_cho.iterrows():
    k = norm_str(r.get("Sub Health Facility"))
    name = clean_val(r.get("Name of CHO"))
    ph = r["Contact_clean"]
    sc = clean_val(r.get("Sub Health Facility"))
    blk = norm_block(clean_val(r.get("Block Name")))
    if k and name:
        if k not in cho_by_sc or (not cho_by_sc[k]["phone"] and ph):
            cho_by_sc[k] = {"name": name, "phone": ph, "sc": sc, "blk": blk}

anm_by_name = {}
for _, r in df_anm.iterrows():
    name = clean_val(r.get("ANM Name"))
    k = norm_name(name)
    ph = r["Contact_clean"]
    if k and ph and k not in anm_by_name:
        anm_by_name[k] = {"name": name, "phone": ph}

cho_by_name = {}
for _, r in df_cho.iterrows():
    name = clean_val(r.get("Name of CHO"))
    k = norm_name(name)
    ph = r["Contact_clean"]
    if k and ph and k not in cho_by_name:
        cho_by_name[k] = {"name": name, "phone": ph}

# Supplement CHO & personnel from HR Directory sheet if present
hr_sheets = [s for s in xl_loc.sheet_names if "hr" in s.lower() and "cho" not in s.lower() and "anm" not in s.lower()]
if hr_sheets:
    df_hr = xl_loc.parse(hr_sheets[0])
    phone_col = "Mobile Number" if "Mobile Number" in df_hr.columns else ("Contact No" if "Contact No" in df_hr.columns else None)
    fac_col = "Facility Name" if "Facility Name" in df_hr.columns else ("Sub Health Facility" if "Sub Health Facility" in df_hr.columns else None)
    name_col = "HR Name" if "HR Name" in df_hr.columns else ("Name of CHO" if "Name of CHO" in df_hr.columns else None)
    desig_col = "Designation" if "Designation" in df_hr.columns else None
    taluka_col = "Taluka" if "Taluka" in df_hr.columns else ("Block Name" if "Block Name" in df_hr.columns else None)
    
    if phone_col and fac_col and name_col:
        df_hr["Contact_clean"] = df_hr[phone_col].apply(clean_phone)
        hr_cho_added = 0
        for _, r in df_hr.iterrows():
            desig = str(r.get(desig_col, "")).strip().lower() if desig_col else "cho"
            name = clean_val(r.get(name_col))
            ph = r["Contact_clean"]
            sc = clean_val(r.get(fac_col))
            blk = norm_block(clean_val(r.get(taluka_col)))
            k = norm_str(sc)
            if "cho" in desig:
                if k and name:
                    if k not in cho_by_sc or (not cho_by_sc[k]["phone"] and ph):
                        cho_by_sc[k] = {"name": name, "phone": ph, "sc": sc, "blk": blk}
                        hr_cho_added += 1
                nk = norm_name(name)
                if nk and ph and nk not in cho_by_name:
                    cho_by_name[nk] = {"name": name, "phone": ph}
            elif "anm" in desig:
                if k and name:
                    if k not in anm_by_sc or (not anm_by_sc[k]["phone"] and ph):
                        anm_by_sc[k] = {"name": name, "phone": ph, "sc": sc, "blk": blk}
                nk = norm_name(name)
                if nk and ph and nk not in anm_by_name:
                    anm_by_name[nk] = {"name": name, "phone": ph}
        if hr_cho_added > 0:
            print(f"  Supplemented {hr_cho_added} additional CHO contacts from {hr_sheets[0]}.")

# Pre-index Subcentre to Block mapping from all authoritative sources
sc_to_blk = {}
for _, r in df_vill.iterrows():
    sc = clean_val(r.get("Subcentre Name"))
    blk = norm_block(clean_val(r.get("Block Name")))
    if sc and blk:
        k = norm_str(sc)
        if k and k not in sc_to_blk:
            sc_to_blk[k] = blk

for k, val in anm_by_sc.items():
    if k and val.get("blk") and k not in sc_to_blk:
        sc_to_blk[k] = val["blk"]

for k, val in cho_by_sc.items():
    if k and val.get("blk") and k not in sc_to_blk:
        sc_to_blk[k] = val["blk"]


# ─────────────────────────────────────────────────────────────
# 3. LOAD OR BUILD FULL ANC & HRP REGISTRY CACHES
# ─────────────────────────────────────────────────────────────
SCHEMA_VERSION = 3
anc_file = find_file(["Data/ANC_Line_list*.xlsx", "ANC_Line_list*.xlsx"])
hrp_file = find_file(["Data/HRP_Line_List*.xlsx", "HRP_Line_List*.xlsx"])
lookup_cache_path = os.path.join(BASE, "registry_lookups.pkl")

def build_registry_indexes(df, label):
    df["MPID_clean"] = df["MP ID"].apply(clean_val) if "MP ID" in df.columns else ""
    df["Mobile_clean"] = df["Mobile Number"].apply(clean_phone) if "Mobile Number" in df.columns else ""
    df["AltMobile_clean"] = df["Alternate Mobile Number"].apply(clean_phone) if "Alternate Mobile Number" in df.columns else ""
    by_mp = df[df["MPID_clean"] != ""].drop_duplicates(subset=["MPID_clean"]).set_index("MPID_clean").to_dict(orient="index")
    by_mob = df[df["Mobile_clean"] != ""].drop_duplicates(subset=["Mobile_clean"]).set_index("Mobile_clean").to_dict(orient="index")
    by_alt_mob = df[df["AltMobile_clean"] != ""].drop_duplicates(subset=["AltMobile_clean"]).set_index("AltMobile_clean").to_dict(orient="index")
    return by_mp, by_mob, by_alt_mob

rebuild_cache = False
lookups = None
if not os.path.exists(lookup_cache_path):
    rebuild_cache = True
else:
    cache_mtime = os.path.getmtime(lookup_cache_path)
    if anc_file and os.path.getmtime(anc_file) > cache_mtime: rebuild_cache = True
    if hrp_file and os.path.getmtime(hrp_file) > cache_mtime: rebuild_cache = True
    if not rebuild_cache:
        try:
            with open(lookup_cache_path, "rb") as f:
                lookups = pickle.load(f)
            if lookups.get("schema_version") != SCHEMA_VERSION:
                rebuild_cache = True
        except Exception:
            rebuild_cache = True

if rebuild_cache and anc_file and hrp_file:
    print("\n[3/5] Building fast registry lookups from full ANC & HRP files (one-time index)...")
    t0 = time.time()
    df_anc_full, anc_meta, anc_skip = read_anmol_report(anc_file, default_skiprows=8)
    print(f"  ANC file: {os.path.basename(anc_file)} | Header row: {anc_skip+1} | Mode: {anc_meta.get('Report Generated on', 'Standard')} ({anc_meta.get('From Date', '?')} to {anc_meta.get('To Date', '?')})")
    anc_by_mp, anc_by_mob, anc_by_alt_mob = build_registry_indexes(df_anc_full, "ANC")

    df_hrp_full, hrp_meta, hrp_skip = read_anmol_report(hrp_file, default_skiprows=7)
    print(f"  HRP file: {os.path.basename(hrp_file)} | Header row: {hrp_skip+1} | Mode: {hrp_meta.get('Report Generated on', 'Standard')} ({hrp_meta.get('From Date', '?')} to {hrp_meta.get('To Date', '?')})")
    hrp_by_mp, hrp_by_mob, hrp_by_alt_mob = build_registry_indexes(df_hrp_full, "HRP")

    with open(lookup_cache_path, "wb") as f:
        pickle.dump({
            "schema_version": SCHEMA_VERSION,
            "anc_meta": anc_meta, "hrp_meta": hrp_meta,
            "anc_by_mp": anc_by_mp, "anc_by_mob": anc_by_mob, "anc_by_alt_mob": anc_by_alt_mob,
            "hrp_by_mp": hrp_by_mp, "hrp_by_mob": hrp_by_mob, "hrp_by_alt_mob": hrp_by_alt_mob,
        }, f)
    print(f"  Indexed & cached in {time.time()-t0:.2f}s ({len(anc_by_mp)} ANC, {len(hrp_by_mp)} HRP).")
elif os.path.exists(lookup_cache_path):
    print("\n[3/5] Loading pre-indexed ANC & HRP registry lookups (instant cache)...")
    if lookups is None:
        with open(lookup_cache_path, "rb") as f:
            lookups = pickle.load(f)
    anc_by_mp = lookups["anc_by_mp"]
    anc_by_mob = lookups["anc_by_mob"]
    anc_by_alt_mob = lookups.get("anc_by_alt_mob", {})
    hrp_by_mp = lookups["hrp_by_mp"]
    hrp_by_mob = lookups["hrp_by_mob"]
    hrp_by_alt_mob = lookups.get("hrp_by_alt_mob", {})
    print(f"  Loaded in < 1s ({len(anc_by_mp)} ANC, {len(hrp_by_mp)} HRP records).")
else:
    anc_by_mp, anc_by_mob, anc_by_alt_mob = {}, {}, {}
    hrp_by_mp, hrp_by_mob, hrp_by_alt_mob = {}, {}, {}


# ─────────────────────────────────────────────────────────────
# 3.5 EXTRACT 12 ANC VISITS (Date, Hb, BP, GA from LMP)
# ─────────────────────────────────────────────────────────────
def extract_12_anc_visits(anc_row):
    if not anc_row:
        return None
    lmp_dt = parse_date_safe(get_col_val(anc_row, "LMP Date"))

    # Resolve the 12 ordered visit columns dynamically so trailing spaces or visit-5 label quirks never break lookups
    date_cols, bp_cols, hb_cols, fh_cols = [], [], [], []
    for k in anc_row.keys():
        base = re.sub(r"\.\d+$", "", str(k)).strip().lower()
        if base == "anc visit date":
            date_cols.append(k)
        elif base == "bp (systolic/diastolic)":
            bp_cols.append(k)
        elif base == "hb":
            hb_cols.append(k)
        elif base.startswith("fundal height"):
            fh_cols.append(k)

    visits = []
    has_any = False
    for i in range(12):
        raw_date = anc_row.get(date_cols[i]) if i < len(date_cols) else None
        raw_bp = anc_row.get(bp_cols[i]) if i < len(bp_cols) else None
        raw_hb = anc_row.get(hb_cols[i]) if i < len(hb_cols) else None
        raw_fh = anc_row.get(fh_cols[i]) if i < len(fh_cols) else None

        has_rec = False
        date_str = "Not Recorded"
        ga_str = "-"
        hb_val = "-"
        hb_alert = False
        bp_val = "-"
        bp_alert = False

        v_dt = parse_date_safe(raw_date)
        if v_dt is not None:
            date_str = v_dt.strftime("%d-%m-%Y")
            has_rec = True
            has_any = True
        else:
            s = clean_val(raw_date, "")
            if s:
                date_str = s
                has_rec = True
                has_any = True

        if has_rec:
            if v_dt is not None and lmp_dt is not None:
                days = (v_dt - lmp_dt).days
                if days >= 0:
                    w = days // 7
                    d = days % 7
                    ga_str = f"{w}w {d}d"
                else:
                    ga_str = "Invalid Date"
            elif clean_val(raw_fh, "") != "":
                ga_str = f"{clean_val(raw_fh)}w (Fundal)"
            else:
                ga_str = "LMP Missing" if lmp_dt is None else "GA Pending"

            if clean_val(raw_hb, "") != "":
                try:
                    hb_num = float(re.findall(r"[\d\.]+", str(raw_hb))[0])
                    hb_val = f"{hb_num:.1f}"
                    if hb_num < 7.0:
                        hb_alert = True
                except Exception:
                    hb_val = clean_val(raw_hb, "Not Done")
            else:
                hb_val = "Not Done"

            if clean_val(raw_bp, "") != "":
                bp_str = clean_val(raw_bp, "Not Done")
                bp_val = bp_str
                bp_parts = re.findall(r"\d+", bp_str)
                if len(bp_parts) >= 2:
                    try:
                        sys_p = int(bp_parts[0])
                        dia_p = int(bp_parts[1])
                        if sys_p >= 140 or dia_p >= 90:
                            bp_alert = True
                    except Exception:
                        pass
            else:
                bp_val = "Not Done"

        visits.append({
            "visit_no": i + 1,
            "has_record": has_rec,
            "date": date_str,
            "ga": ga_str,
            "hb": hb_val,
            "hb_alert": hb_alert,
            "bp": bp_val,
            "bp_alert": bp_alert
        })
    return visits if has_any else None

# ─────────────────────────────────────────────────────────────
# 3.6 EXTRACT HRP MANAGEMENT & DEMOGRAPHICS
# ─────────────────────────────────────────────────────────────
def get_demo_val(hrp_row, anc_row, *candidates, default="-"):
    val = clean_val(get_col_val(hrp_row, *candidates), "")
    if not val and anc_row is not None:
        val = clean_val(get_col_val(anc_row, *candidates), "")
    return val if val else default

def get_demo_date(hrp_row, anc_row, *candidates):
    raw = get_col_val(hrp_row, *candidates)
    fmt = format_date_safe(raw, "-")
    if fmt == "-" and anc_row is not None:
        fmt = format_date_safe(get_col_val(anc_row, *candidates), "-")
    return fmt

def extract_hrp_details(hrp_row, anc_row=None):
    # Demographics from ANMOL (HRP with ANC fallback)
    husband = get_demo_val(hrp_row, anc_row, "Husband  Name", "Husband Name", default="Not Recorded")
    age = get_demo_val(hrp_row, anc_row, "Age", default="-")
    parity = get_demo_val(hrp_row, anc_row, "Parity", default="-")
    blood_group = get_demo_val(hrp_row, anc_row, "Blood Group Name", default="Not Recorded")
    height = get_demo_val(hrp_row, anc_row, "Height", default="-")
    pw_reg_date = get_demo_date(hrp_row, anc_row, "PW Registration Date")
    lmp_date = get_demo_date(hrp_row, anc_row, "LMP Date")
    edd_date = get_demo_date(hrp_row, anc_row, "EDD Date")

    anmol_name = get_demo_val(hrp_row, anc_row, "Name of Pregnant Woman", default="")
    anmol_block = get_demo_val(hrp_row, anc_row, "Health Block Name", default="")
    anmol_sc = get_demo_val(hrp_row, anc_row, "Health Sub Centre Name", default="")
    anmol_vill = get_demo_val(hrp_row, anc_row, "Village Name", default="")
    anmol_fac = get_demo_val(hrp_row, anc_row, "Health Facility Name", default="")

    # Risk Factors & Management from HRP Linelist
    risk_badges = []
    is_doses = []
    is_count = 0
    fcm_given = "No"
    fcm_fac = "-"
    bt_units = "0"
    pih_mgmt = "None Recorded"
    gdm_mgmt = "No"
    on_mnt = "No"
    on_metformin = "No"
    on_insulin = "No"
    ppbs_val = "-"
    gestosis_score = "-"
    gestosis_managed = "No"
    usg_status = "Not Done"
    tagged_delivery_facility = "-"

    if hrp_row is not None:
        # 1. PIH / Hypertensive Disorders
        if clean_val(get_col_val(hrp_row, "Identified with PIH (Yes/No)"), "").lower() == "yes":
            risk_badges.append("PIH / Hypertensive Disorder")
            raw_pih = clean_val(get_col_val(hrp_row, "PIH Management Done (If Yes in PIH) (Methyledopa/Labetalol/Inj. MgSO4/ Nifedipine)"), "None Recorded")
            if raw_pih != "-": pih_mgmt = raw_pih

        # 2. Anemia Status
        if clean_val(get_col_val(hrp_row, "If severe anemia (Yes/No)"), "").lower() == "yes":
            risk_badges.append("Severe Anemia (Hb < 7 g/dL)")
        elif clean_val(get_col_val(hrp_row, "If moderate anemia (Yes/No)"), "").lower() == "yes":
            risk_badges.append("Moderate Anemia (Hb 7-9.9 g/dL)")

        # 3. Sickle Cell Disease
        scd_val = clean_val(get_col_val(hrp_row, "Result of sickle cell test (1. Trait 2. Disease  3. Thalassemia 4. Sickle beta Thalassemia 5.Negative 6. Not done)"), "")
        if any(k in scd_val.lower() for k in ["trait", "disease", "thalassemia", "sickle"]):
            risk_badges.append(f"Sickle Cell: {scd_val}")

        # 4. GDM
        if clean_val(get_col_val(hrp_row, "GDM Positive"), "").lower() == "yes":
            risk_badges.append("Gestational Diabetes (GDM Positive)")

        # 5. Previous LSCS
        if clean_val(get_col_val(hrp_row, "Previous LSCS"), "").lower() == "yes":
            risk_badges.append("Previous LSCS")

        # 6. Past Illness & Complications
        if clean_val(get_col_val(hrp_row, "Past History of Illness (Yes/No)"), "").lower() == "yes":
            ill = clean_val(get_col_val(hrp_row, "Past Illness History"), "")
            risk_badges.append(f"Past Illness: {ill}" if ill else "Past Medical Illness")

        if clean_val(get_col_val(hrp_row, "Complication in Last Pregnancy (Yes/No)"), "").lower() == "yes":
            comp = clean_val(get_col_val(hrp_row, "Last Pregnancy Complications"), "")
            risk_badges.append(f"Past Complication: {comp}" if comp else "Past Pregnancy Complication")

        # 7. Gestosis Score
        g_sc = clean_val(get_col_val(hrp_row, "Gestosis Score"), "")
        if g_sc and g_sc != "-":
            gestosis_score = g_sc
            risk_badges.append(f"Gestosis Score: {g_sc}")

        # 8. Iron Sucrose Doses (1 to 5)
        for i in range(1, 6):
            d_raw = get_col_val(hrp_row, f"Iron sucrose dose {i} (Date)")
            d_fmt = format_date_safe(d_raw)
            if d_fmt != "-":
                is_doses.append({"dose": i, "date": d_fmt, "given": True})
                is_count += 1
            else:
                is_doses.append({"dose": i, "date": "-", "given": False})

        # 9. Inj FCM
        if clean_val(get_col_val(hrp_row, "Inj FCM given (Yes/No)"), "").lower() == "yes":
            fcm_given = "Yes"
            fcm_fac = clean_val(get_col_val(hrp_row, "Facility Name where FCM given"), "-")

        # 10. Blood Transfusions (BT units)
        bt_clean = clean_val(get_col_val(hrp_row, "Number of Blood transfusion units (If BT Given Only)"), "0")
        if bt_clean not in ["0", "-"]:
            bt_units = bt_clean

        # 11. GDM Management
        gdm_mgmt = clean_val(get_col_val(hrp_row, "GDM Mangement", "GDM Management"), "No")
        on_mnt = clean_val(get_col_val(hrp_row, "On MNT"), "No")
        on_metformin = clean_val(get_col_val(hrp_row, "On Metformin"), "No")
        on_insulin = clean_val(get_col_val(hrp_row, "On Insulin"), "No")
        ppbs_val = clean_val(get_col_val(hrp_row, "PPBS value"), "-")
        gestosis_managed = clean_val(get_col_val(hrp_row, "Gestosis Managed"), "No")

        # 12. USG
        for k in hrp_row.keys():
            if "usg" in str(k).lower():
                usg_status = clean_val(hrp_row.get(k), "Not Done")
                break

        tagged_delivery_facility = clean_val(get_col_val(hrp_row, "Tagged facility for delivery"), "-")
    elif anc_row is not None:
        for k in anc_row.keys():
            if "usg" in str(k).lower():
                usg_status = clean_val(anc_row.get(k), "Not Done")
                break

    return {
        "anmol_patient_name": anmol_name,
        "husband_name": husband,
        "age": age,
        "parity": parity,
        "blood_group": blood_group,
        "height": height,
        "pw_registration_date": pw_reg_date,
        "lmp_date": lmp_date,
        "edd_date": edd_date,
        "anmol_block": anmol_block,
        "anmol_subcentre": anmol_sc,
        "anmol_village": anmol_vill,
        "anmol_facility": anmol_fac,
        "hrp_risk_badges": risk_badges,
        "iron_sucrose_doses": is_doses,
        "iron_sucrose_total_given": is_count,
        "inj_fcm_given": fcm_given,
        "fcm_facility": fcm_fac,
        "blood_transfusion_units": bt_units,
        "pih_management": pih_mgmt,
        "gdm_management": gdm_mgmt,
        "on_mnt": on_mnt,
        "on_metformin": on_metformin,
        "on_insulin": on_insulin,
        "ppbs_value": ppbs_val,
        "gestosis_score": gestosis_score,
        "gestosis_managed": gestosis_managed,
        "usg_status": usg_status,
        "tagged_delivery_facility": tagged_delivery_facility
    }

# ─────────────────────────────────────────────────────────────
# 4. CLINICAL & LOCATION ENRICHMENT
# ─────────────────────────────────────────────────────────────
def categorize_clinical(diag_raw):
    d = str(diag_raw).lower()
    # In adverse outcome linelist, all SCD or Sickle cell entries represent crisis/complications
    is_scd = any(k in d for k in ["scd", "sickle", "hbss", "hb-ss", "hb ss", "sickle cell"])
    is_convulsion = "convulsion" in d
    has_isolated_eclampsia = bool(re.search(r"(?<!pre\s)(?<!pre-)(?<!pre)eclampsia", d))
    is_eclamp = is_convulsion or has_isolated_eclampsia
    is_preeclamp = "preeclampsia" in d or "pre eclampsia" in d or "pre-eclampsia" in d or "pih" in d
    is_anemia = "anemia" in d or "anaemia" in d

    if is_scd:
        category = "Sickle Cell Disease Crisis"
        sub_type = "SCD Crisis with Complications"
    elif is_eclamp:
        category = "Hypertensive Disorders (Eclampsia)"
        sub_type = "Eclampsia / Convulsions"
    elif is_preeclamp:
        category = "Hypertensive Disorders (Severe Preeclampsia)"
        sub_type = "Severe Preeclampsia / PIH"
    elif is_anemia:
        category = "Severe Anemia"
        sub_type = "Severe Anemia (Hb < 7 g/dL)"
    else:
        category = "Other Adverse Outcome"
        sub_type = "Unclassified"

    return category, sub_type

def check_out_of_district(full_text):
    if any(k in full_text for k in ["sendhwa", "shendhwa", "kamod"]):
        return True, "Barwani", "Out of District", "Sendhwa (Barwani)", "Out of District (Barwani)"
    if "thikri" in full_text:
        return True, "Barwani", "Out of District", "Thikri (Barwani)", "Out of District (Barwani)"
    if "rajpur" in full_text or "nagalwadi" in full_text:
        return True, "Barwani", "Out of District", "Rajpur (Barwani)", "Out of District (Barwani)"
    if any(k in full_text for k in ["nepanagar", "dahinala"]):
        return True, "Burhanpur", "Out of District", "Nepanagar (Burhanpur)", "Out of District (Burhanpur)"
    if "dharampuri" in full_text:
        return True, "Dhar", "Out of District", "Dharampuri (Dhar)", "Out of District (Dhar)"
    if any(k in full_text for k in ["punasa", "punasala", "ichapur"]):
        return True, "Khandwa", "Out of District", "Punasa (Khandwa)", "Out of District (Khandwa)"
    if any(k in full_text for k in ["jalgaon", "maharashtra", "pawal"]):
        return True, "Jalgaon (Maharashtra)", "Out of District", "Pawal Tehsil (Jalgaon, MH)", "Out of District (Maharashtra)"
    return False, "", "", "", ""

print(f"\n[4/5] Triangulating {len(df_adv)} adverse cases with registries & frontline staff...")

enriched_records = []
for idx, r in df_adv.iterrows():
    sr = int(r["Sr No"])
    name = str(r.get("Patient Name", "")).strip()
    addr = str(r.get("Address", "")).strip() if pd.notna(r.get("Address")) else ""
    vill_raw = str(r.get("village", "")).strip() if pd.notna(r.get("village")) else ""
    ref_raw = str(r.get("Referred from", "")).strip() if pd.notna(r.get("Referred from")) else ""
    sc_raw = str(r.get("Sub centre", "")).strip() if pd.notna(r.get("Sub centre")) else ""
    blk_raw = str(r.get("Block", "")).strip() if pd.notna(r.get("Block")) else ""
    diag_raw = str(r.get("Diagnosis", "")).strip() if pd.notna(r.get("Diagnosis")) else "Unspecified"
    mother_raw = str(r.get("Mother status", "")).strip() if pd.notna(r.get("Mother status")) else "Not recorded"
    baby_raw = str(r.get("Baby status", "")).strip() if pd.notna(r.get("Baby status")) else "Not recorded"
    sncu_raw = str(r.get("Transfer of baby to sncu reason", "")).strip() if pd.notna(r.get("Transfer of baby to sncu reason")) else "No"
    mob = r["mob_clean"]
    mp = r["mp_clean"]
    adm_date = r["adm_date"]
    adm_month = r["adm_month"]

    referred_facility = standardize_referral_facility(ref_raw)

    cat, sub_type = categorize_clinical(diag_raw)

    m_lower = mother_raw.lower()
    if "died" in m_lower or "death" in m_lower:
        mother_status_norm = "Maternal Death"
    elif "refer" in m_lower or "indore" in m_lower:
        mother_status_norm = "Critical Near-Miss (Tertiary Referral)"
    elif "live" in m_lower:
        mother_status_norm = "Survived / Discharged"
    else:
        mother_status_norm = "Not Recorded"

    b_lower = baby_raw.lower()
    if any(k in b_lower for k in ["iud", "iufd", "stillbirth", "msb"]):
        baby_status_norm = "Stillbirth / IUFD"
    elif any(k in b_lower for k in ["died", "death"]):
        baby_status_norm = "Early Neonatal Death"
    elif "live" in b_lower:
        baby_status_norm = "Live Birth"
    else:
        baby_status_norm = "Not Recorded"

    s_lower = sncu_raw.lower()
    is_sncu = any(k in s_lower for k in ["yes", "shift", "lbw", "gasping", "msl"]) or "death in sncu" in b_lower

    # 1. Match against ANC & HRP (MPID -> Primary Mobile -> Verified Alternate Mobile)
    def match_registry(by_mp, by_mob, by_alt_mob):
        if mp != "" and mp in by_mp:
            return by_mp[mp]
        if mob != "" and mob in by_mob:
            return by_mob[mob]
        if mob != "" and mob in by_alt_mob:
            cand = by_alt_mob[mob]
            if is_name_compatible(name, cand.get("Name of Pregnant Woman", ""), mp, cand.get("MP ID", "")):
                return cand
        return None

    anc_match = match_registry(anc_by_mp, anc_by_mob, anc_by_alt_mob)
    hrp_match = match_registry(hrp_by_mp, hrp_by_mob, hrp_by_alt_mob)

    # Location Triangulation
    assigned_district = "Khargone (West Nimar)"
    assigned_block = ""
    assigned_sc = ""
    assigned_village = ""
    is_khargone = True
    sub_area = ""
    match_status = ""

    # Check Out-of-District first
    full_text = f"{addr} {vill_raw} {ref_raw} {sc_raw} {blk_raw}".lower()
    is_out, out_dist, out_blk, out_sub, out_status = check_out_of_district(full_text)
    if is_out:
        is_khargone = False
        assigned_district = out_dist
        assigned_block = out_blk
        sub_area = out_sub
        match_status = out_status

    # If registry matched, use verified registry location
    ref_row = hrp_match if hrp_match is not None else anc_match
    if ref_row is not None:
        reg_blk = clean_val(ref_row.get("Health Block Name", ""), "")
        reg_sc = clean_val(ref_row.get("Health Sub Centre Name", ""), "")
        reg_vill = clean_val(ref_row.get("Village Name", ""), "")
        
        if reg_blk:
            assigned_block = reg_blk
            assigned_sc = reg_sc
            cleaned_reg_vill = clean_village(reg_vill)
            assigned_village = cleaned_reg_vill
            is_khargone = True
            assigned_district = "Khargone (West Nimar)"
            sub_area = f"{reg_sc} ({cleaned_reg_vill})" if cleaned_reg_vill else reg_sc
            match_status = f"Verified via {'HRP' if hrp_match is not None else 'ANC'} Registry"

    # If not assigned block yet, check stated fields
    if not assigned_block:
        blk_lower = blk_raw.lower()
        if "oon" in blk_lower or "oon" in full_text:
            assigned_block = "Khargone"
            sub_area = "PHC Oon Sector"
            match_status = "Matched (Khargone - Oon Sector)"
        elif "jhirniya" in blk_lower or "jhiranya" in blk_lower:
            assigned_block = "Jhiranya"
            sub_area = "Jhiranya Block"
            match_status = "Matched (Jhiranya)"
        elif "barwah" in blk_lower or "sanawad" in full_text:
            assigned_block = "Barwaha"
            sub_area = "Barwaha / Sanawad Block"
            match_status = "Matched (Barwaha)"
        elif "gogawa" in blk_lower or "gogaon" in blk_lower:
            assigned_block = "Gogaon"
            sub_area = "Gogaon Block"
            match_status = "Matched (Gogaon)"
        elif "kasrawad" in blk_lower:
            assigned_block = "Kasrawad"
            sub_area = "Kasrawad Block"
            match_status = "Matched (Kasrawad)"
        elif "bhagwanpura" in blk_lower or "sirvel" in full_text:
            assigned_block = "Bhagwanpura"
            sub_area = "Bhagwanpura Block"
            match_status = "Matched (Bhagwanpura)"
        elif "bhikangao" in blk_lower or "bhikangaon" in blk_lower:
            assigned_block = "Bhikangaon"
            sub_area = "Bhikangaon Block"
            match_status = "Matched (Bhikangaon)"
        elif "segao" in blk_lower or "segaon" in blk_lower:
            assigned_block = "Segaon"
            sub_area = "Segaon Block"
            match_status = "Matched (Segaon)"
        elif "maheshwar" in blk_lower:
            assigned_block = "Maheshwar"
            sub_area = "Maheshwar Block"
            match_status = "Matched (Maheshwar)"
        elif "khargone" in blk_lower:
            assigned_block = "Khargone"
            sub_area = "Khargone Block"
            match_status = "Matched (Khargone)"

    # If assigned_sc is still empty, search village in Village list
    if not assigned_sc and is_khargone:
        combined_lower = f"{addr} {vill_raw} {sc_raw}".lower()
        if "senkheda" in combined_lower or "sinkhedi" in combined_lower:
            assigned_sc = "SHC Sinkhedi New"
            assigned_village = "Sengwi / Sinkhedi"
            assigned_block = "Segaon"
        elif "heerapur" in combined_lower:
            assigned_sc = "SHC Ambakheda"
            assigned_village = "Heerapur"
            assigned_block = "Bhagwanpura"
        elif "tharadpura" in combined_lower:
            assigned_sc = "SHC Ambakheda"
            assigned_village = "Tharadpura"
            assigned_block = "Bhagwanpura"
        elif "mogawa" in combined_lower:
            assigned_sc = "SHC Mogawa"
            assigned_village = "Mogawa"
            assigned_block = "Barwaha"
        elif "gorakhpur" in combined_lower:
            assigned_sc = "SHC Gorakhpur"
            assigned_village = "Gorakhpur"
            assigned_block = "Jhiranya"
        elif "kanjhar" in combined_lower:
            assigned_sc = "SHC Kanjhar"
            assigned_village = "Kanjhar"
            assigned_block = "Bhikangaon"
        elif "sapatiya" in combined_lower:
            assigned_sc = "SHC Saikheda"
            assigned_village = "Sapatiya"
            assigned_block = "Jhiranya"
        elif "aawaliya" in combined_lower:
            assigned_sc = "SHC Bhagwanpura New1"
            assigned_village = "Aawaliya"
            assigned_block = "Bhikangaon"
        elif "umariya" in combined_lower:
            assigned_sc = "SHC Umariya"
            assigned_village = "Umariya"
            assigned_block = "Barwaha"
        elif "chandawad" in combined_lower:
            assigned_sc = "SHC Banher"
            assigned_village = "Chandawad"
            assigned_block = "Bhagwanpura"
        else:
            for w in re.findall(r"[a-z]{4,}", combined_lower):
                if w in ["chc", "phc", "refer", "ward", "teh", "gram", "faliya", "sanawad", "bhikangao", "jhirniya", "bhagwanpura", "khargone", "segaon", "barwah"]:
                    continue
                m_v = df_vill[(df_vill["Block Name"].fillna("").str.lower() == assigned_block.lower()) & (df_vill["Village Name"].fillna("").str.lower() == w)]
                if len(m_v) == 0:
                    m_v = df_vill[df_vill["Village Name"].fillna("").str.lower() == w]
                if len(m_v) > 0:
                    v_hit = m_v.iloc[0]
                    assigned_sc = str(v_hit["Subcentre Name"])
                    assigned_village = clean_village(v_hit["Village Name"])
                    if not assigned_block:
                        assigned_block = str(v_hit["Block Name"])
                    break

    # Fallback to Out of District if unmapped
    if not assigned_block:
        target_check = norm_str(assigned_sc if assigned_sc else sc_raw)
        if is_khargone and target_check and target_check in sc_to_blk:
            assigned_block = sc_to_blk[target_check]
            is_khargone = True
            assigned_district = "Khargone (West Nimar)"
            sub_area = f"{assigned_sc if assigned_sc else sc_raw} (Hierarchy SC)"
            match_status = "Matched via Location Hierarchy"
        elif referred_facility in FACILITY_TO_BLOCK and FACILITY_TO_BLOCK[referred_facility] != "Out of District":
            assigned_block = FACILITY_TO_BLOCK[referred_facility]
            is_khargone = True
            assigned_district = "Khargone (West Nimar)"
            if not sub_area:
                sub_area = f"Referred from {referred_facility}"
            match_status = f"Matched via Referral Facility ({referred_facility})"
        else:
            assigned_block = "Out of District"
            is_khargone = False
            assigned_district = "Out of District"
            sub_area = "Unmapped Location"
            match_status = "Unmapped / Out of District"

    assigned_block = norm_block(assigned_block)

    # Frontline Workers
    anm_name, anm_phone, cho_name, cho_phone, asha_name = "", "", "", "", ""

    if ref_row is not None:
        raw_anm = str(ref_row.get("Name of ANM", "")).strip()
        raw_cho = str(ref_row.get("CHO Name", "")).strip()
        raw_asha = str(ref_row.get("Name of ASHA", "")).strip()
        if raw_anm and raw_anm.lower() not in ["nan", "none", "null", ""]: anm_name = raw_anm
        if raw_cho and raw_cho.lower() not in ["nan", "none", "null", ""]: cho_name = raw_cho
        if raw_asha and raw_asha.lower() not in ["nan", "none", "null", ""]: asha_name = raw_asha

    target_sc = assigned_sc if assigned_sc else sc_raw
    sc_k = norm_str(target_sc)
    if is_khargone and sc_k and (not assigned_block or assigned_block == "Out of District"):
        if sc_k in sc_to_blk:
            assigned_block = norm_block(sc_to_blk[sc_k])

    if sc_k and sc_k in anm_by_sc:
        if not anm_name or anm_name == "Unrecorded (DH Direct Case)": anm_name = anm_by_sc[sc_k]["name"]
        if not anm_phone: anm_phone = anm_by_sc[sc_k]["phone"]
        if is_khargone and (not assigned_block or assigned_block == "Out of District") and anm_by_sc[sc_k]["blk"]:
            assigned_block = norm_block(anm_by_sc[sc_k]["blk"])
    if sc_k and sc_k in cho_by_sc:
        if not cho_name or cho_name == "Unrecorded (DH Direct Case)": cho_name = cho_by_sc[sc_k]["name"]
        if not cho_phone: cho_phone = cho_by_sc[sc_k]["phone"]
        if is_khargone and (not assigned_block or assigned_block == "Out of District") and cho_by_sc[sc_k]["blk"]:
            assigned_block = norm_block(cho_by_sc[sc_k]["blk"])

    if anm_name and not anm_phone:
        nk = norm_name(anm_name)
        if nk in anm_by_name: anm_phone = anm_by_name[nk]["phone"]
    if cho_name and not cho_phone:
        nk = norm_name(cho_name)
        if nk in cho_by_name: cho_phone = cho_by_name[nk]["phone"]

    if not anm_name and not cho_name:
        if not is_khargone:
            anm_name, cho_name, asha_name = "Out of District Staff", "Out of District CHO", "Out of District ASHA"
        else:
            anm_name, cho_name, asha_name = "Unrecorded (DH Direct Case)", "Unrecorded (DH Direct Case)", "Unrecorded (DH Direct Case)"

    staff_display_parts = []
    if anm_name and anm_name != "Unrecorded (DH Direct Case)":
        staff_display_parts.append(f"ANM: {anm_name}" + (f" (Ph: {anm_phone})" if anm_phone else ""))
    if cho_name and cho_name != "Unrecorded (DH Direct Case)":
        staff_display_parts.append(f"CHO: {cho_name}" + (f" (Ph: {cho_phone})" if cho_phone else ""))
    if asha_name and asha_name != "Unrecorded (DH Direct Case)":
        staff_display_parts.append(f"ASHA: {asha_name}")
    
    frontline_workers_str = " | ".join(staff_display_parts) if staff_display_parts else "Unrecorded / Direct DH Case"

    # HRP Details
    hrp_flagged_cat = "Not Flagged in HRP"
    pih_mgmt = "None"
    fcm_given = "No"
    bt_units = "0"

    if hrp_match is not None:
        hrp_cats = []
        if clean_val(get_col_val(hrp_match, "Identified with PIH (Yes/No)"), "").lower() == "yes":
            hrp_cats.append("PIH / Hypertensive Disorder")
            pih_mgmt = clean_val(get_col_val(hrp_match, "PIH Management Done (If Yes in PIH) (Methyledopa/Labetalol/Inj. MgSO4/ Nifedipine)"), "None")
        if clean_val(get_col_val(hrp_match, "If severe anemia (Yes/No)"), "").lower() == "yes":
            hrp_cats.append("Severe Anemia")
        elif clean_val(get_col_val(hrp_match, "If moderate anemia (Yes/No)"), "").lower() == "yes":
            hrp_cats.append("Moderate Anemia")
        
        scd_val = clean_val(get_col_val(hrp_match, "Result of sickle cell test (1. Trait 2. Disease  3. Thalassemia 4. Sickle beta Thalassemia 5.Negative 6. Not done)"), "")
        if any(k in scd_val.lower() for k in ["trait", "disease", "thalassemia", "sickle"]):
            hrp_cats.append(f"Sickle Cell ({scd_val})")
        
        if clean_val(get_col_val(hrp_match, "GDM Positive"), "").lower() == "yes":
            hrp_cats.append("Gestational Diabetes (GDM)")
        if clean_val(get_col_val(hrp_match, "Previous LSCS"), "").lower() == "yes":
            hrp_cats.append("Previous LSCS")
        
        if clean_val(get_col_val(hrp_match, "Inj FCM given (Yes/No)"), "").lower() == "yes":
            fcm_given = "Yes"

        bt_clean = clean_val(get_col_val(hrp_match, "Number of Blood transfusion units (If BT Given Only)"), "0")
        if bt_clean not in ["0", "-"]:
            bt_units = bt_clean

        hrp_flagged_cat = "; ".join(hrp_cats) if hrp_cats else "Flagged High Risk on Portal"

    bmo_actions = [
        "1) Do community audit why condition was not resolved?",
        "2) Ask in review meeting to MO and CHO why women presented with adverse outcome?",
        "3) If found any system gaps try to resolve."
    ]

    # Extract 12 ANC Visits if matched
    anc_records = None
    anc_lmp = ""
    if anc_match is not None:
        anc_records = extract_12_anc_visits(anc_match)
        fmt_lmp = format_date_safe(get_col_val(anc_match, "LMP Date"), "")
        if fmt_lmp:
            anc_lmp = fmt_lmp

    # Extract Full ANMOL Demographics & HRP Management Details
    hrp_details = extract_hrp_details(hrp_match, anc_match)

    record = {
        "sr_no": sr,
        "mpid": mp if mp else "Not Available",
        "patient_name": name,
        "mobile_number": mob if mob else "Not Available",
        "admission_month": adm_month,
        "admission_date": adm_date,
        "stated_address": addr,
        "stated_subcentre": sc_raw if sc_raw else "Not Specified",
        "stated_block": blk_raw if blk_raw else "Missing",
        "referred_from_raw": ref_raw,
        "referred_facility": referred_facility,
        "referred_facility_block": FACILITY_TO_BLOCK.get(referred_facility, ""),
        "diagnosis_raw": diag_raw,
        "clinical_category": cat,
        "clinical_sub_type": sub_type,
        "mother_status": mother_raw,
        "mother_status_norm": mother_status_norm,
        "baby_status": baby_raw,
        "baby_status_norm": baby_status_norm,
        "sncu_reason": sncu_raw,
        "is_sncu_admission": is_sncu,
        "is_khargone_district": is_khargone,
        "assigned_district": assigned_district,
        "assigned_block": assigned_block,
        "sub_location_area": sub_area,
        "assigned_subcentre": assigned_sc if assigned_sc else (sc_raw if sc_raw else "Not Specified"),
        "assigned_village": clean_village(assigned_village if assigned_village else (vill_raw if vill_raw else addr)),
        "hierarchy_match_status": match_status,
        "anc_registry_matched": anc_match is not None,
        "anc_records": anc_records,
        "anc_lmp_date": anc_lmp or hrp_details.get("lmp_date", "-"),
        "anm_name": anm_name,
        "anm_phone": anm_phone,
        "cho_name": cho_name,
        "cho_phone": cho_phone,
        "asha_name": asha_name,
        "frontline_workers": frontline_workers_str,
        "hrp_matched": hrp_match is not None,
        "hrp_flagged_category": hrp_flagged_cat,
        "pih_management_done": pih_mgmt,
        "inj_fcm_given": fcm_given,
        "blood_transfusion_units": bt_units,
        **hrp_details,
        "bmo_feedback_action": " ".join(bmo_actions)
    }
    enriched_records.append(record)

df_enriched = pd.DataFrame(enriched_records)

# ─────────────────────────────────────────────────────────────
# 5. BLOCK SCORECARD & SUMMARY PAYLOAD
# ─────────────────────────────────────────────────────────────
df_khargone = df_enriched[df_enriched["is_khargone_district"]].copy()

blk_summary = df_khargone.groupby("assigned_block").agg(
    Total_Adverse_Cases=("sr_no", "count"),
    Severe_Preeclampsia=("clinical_category", lambda x: (x == "Hypertensive Disorders (Severe Preeclampsia)").sum()),
    Eclampsia=("clinical_category", lambda x: (x == "Hypertensive Disorders (Eclampsia)").sum()),
    Severe_Anemia=("clinical_category", lambda x: (x == "Severe Anemia").sum()),
    Sickle_Cell_Crisis=("clinical_category", lambda x: (x == "Sickle Cell Disease Crisis").sum()),
    Stillbirths_IUFD=("baby_status_norm", lambda x: (x == "Stillbirth / IUFD").sum()),
    SNCU_Transfers=("is_sncu_admission", "sum"),
    Neonatal_Deaths=("baby_status_norm", lambda x: (x == "Early Neonatal Death").sum())
).reset_index()

blk_summary = blk_summary.sort_values("assigned_block")

json_payload = {
    "summary": {
        "total_cases": len(df_enriched),
        "khargone_cases": int(df_enriched["is_khargone_district"].sum()),
        "out_of_district_cases": int((~df_enriched["is_khargone_district"]).sum()),
        "severe_anemia_count": int((df_enriched["clinical_category"] == "Severe Anemia").sum()),
        "severe_preeclampsia_count": int((df_enriched["clinical_category"] == "Hypertensive Disorders (Severe Preeclampsia)").sum()),
        "eclampsia_count": int((df_enriched["clinical_category"] == "Hypertensive Disorders (Eclampsia)").sum()),
        "scd_crisis_count": int((df_enriched["clinical_category"] == "Sickle Cell Disease Crisis").sum()),
        "maternal_deaths": int((df_enriched["mother_status_norm"] == "Maternal Death").sum()),
        "stillbirths_iufd": int((df_enriched["baby_status_norm"] == "Stillbirth / IUFD").sum()),
        "neonatal_deaths": int((df_enriched["baby_status_norm"] == "Early Neonatal Death").sum()),
        "sncu_transfers": int(df_enriched["is_sncu_admission"].sum()),
        "hrp_matched_count": int(df_enriched["hrp_matched"].sum()),
        "months": sorted(list(df_enriched["admission_month"].unique())),
        "referral_facilities": sorted(list(df_enriched["referred_facility"].unique())),
        "facility_to_block": FACILITY_TO_BLOCK
    },
    "block_summary": blk_summary.to_dict(orient="records"),
    "cases": df_enriched.to_dict(orient="records")
}

# 1. Save bmo_dashboard_data.json
json_path = os.path.join(BASE, "bmo_dashboard_data.json")
with open(json_path, "w", encoding="utf-8") as f:
    json.dump(json_payload, f, indent=2)
print(f"\n[5/5] Saved bmo_dashboard_data.json ({len(df_enriched)} cases).")

# 2. Update index.html directly with fresh data
html_path = os.path.join(BASE, "index.html")
if not os.path.exists(html_path):
    html_path = os.path.join(BASE, "BMO_Adverse_Outcome_Dashboard.html")

if os.path.exists(html_path):
    with open(html_path, "r", encoding="utf-8") as f:
        html_content = f.read()

    marker = "<!-- Raw Data Injection -->"
    idx_m = html_content.find(marker)
    if idx_m != -1:
        idx_sc = html_content.find("<script", idx_m)
        if idx_sc != -1:
            idx1 = html_content.find(">", idx_sc) + 1
            idx2 = html_content.find("</script>", idx1)
            if idx2 != -1:
                json_str = json.dumps(json_payload, indent=2)
                html_content = (
                    html_content[:idx1]
                    + "\n    const DATA = " + json_str + ";\n    window.DATA = DATA;\n  "
                    + html_content[idx2:]
                )
            
            # Update 'Last update on DD-MM-YYYY' badge with current date
            today_str = time.strftime("%d-%m-%Y")
            html_content = re.sub(r"Last update on \d{2}-\d{2}-\d{4}", f"Last update on {today_str}", html_content)
            
            # Synchronize static HTML fallback placeholders
            n_tot = json_payload["summary"]["total_cases"]
            n_kh = json_payload["summary"]["khargone_cases"]
            n_out = json_payload["summary"]["out_of_district_cases"]
            n_mat = json_payload["summary"]["maternal_deaths"]
            html_content = re.sub(r"Showing all \d+ adverse cases", f"Showing all {n_tot} adverse cases", html_content)
            html_content = re.sub(r'(id="kpi-total">)\d+(</div>)', rf'\g<1>{n_tot}\g<2>', html_content)
            html_content = re.sub(r'(id="kpi-khargone">)\d+(</div>)', rf'\g<1>{n_kh}\g<2>', html_content)
            html_content = re.sub(r'(id="kpi-out">)\d+(</div>)', rf'\g<1>{n_out}\g<2>', html_content)
            html_content = re.sub(r'(id="kpi-maternal-death">)\d+(</div>)', rf'\g<1>{n_mat}\g<2>', html_content)
            html_content = re.sub(r'(id="linelist-counter"[^>]*>\s*)\d+\s+Patients(\s*</span>)', rf'\g<1>{n_tot} Patients\g<2>', html_content)
            
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(html_content)
            print(f"  Updated {os.path.basename(html_path)} with live data and date ({today_str}) embedded!")
        else:
            print(f"  WARNING: Could not find closing </script> tag after const DATA in {os.path.basename(html_path)}.")
    else:
        print(f"  WARNING: Could not find 'const DATA =' in {os.path.basename(html_path)}.")
else:
    print("  WARNING: index.html not found.")

# 3. Auto-Generate All Excel Reports
print("\n" + "-" * 60)
print("  TRIGGERING EXCEL REPORT GENERATOR (generate_styled_excel.py)")
print("-" * 60)
excel_script = os.path.join(BASE, "generate_styled_excel.py")
if os.path.exists(excel_script):
    res = subprocess.run([sys.executable, excel_script], capture_output=True, text=True)
    print(res.stdout)
    if res.returncode != 0:
        print("WARNING: Excel report generation failed:", res.stderr)
    else:
        print("All Excel reports successfully regenerated in Excel Reports/ folder.")
else:
    print("WARNING: generate_styled_excel.py not found.")

# 4. Auto-Push to GitHub (skip with --no-push)
if "--no-push" in sys.argv:
    print("\n" + "-" * 60)
    print("  SKIPPING GITHUB PUSH (--no-push flag set)")
    print("-" * 60)
else:
    print("\n" + "-" * 60)
    print("  PUSHING UPDATED PROJECT FILES TO GITHUB")
    print("-" * 60)
    try:
        today_str = time.strftime("%d-%m-%Y")
        # Stage all tracked/untracked changes
        subprocess.run(["git", "add", "-A"], cwd=BASE, check=True)
        
        # Check if there are changes to commit
        status_proc = subprocess.run(["git", "status", "--porcelain"], cwd=BASE, capture_output=True, text=True, check=True)
        if status_proc.stdout.strip():
            commit_msg = f"Auto-update adverse outcome dashboard data: {today_str} ({len(df_enriched)} cases)"
            subprocess.run(["git", "commit", "-m", commit_msg], cwd=BASE, check=True)
            print(f"  Committed changes: '{commit_msg}'")
        else:
            print("  Git working tree clean. Checking for unpushed commits...")

        # Push whenever there are commits ahead of origin/main or changes were committed
        ahead_proc = subprocess.run(["git", "rev-list", "--count", "origin/main..HEAD"], cwd=BASE, capture_output=True, text=True)
        ahead_count = int(ahead_proc.stdout.strip()) if ahead_proc.returncode == 0 and ahead_proc.stdout.strip().isdigit() else 1
        if ahead_count > 0:
            push_proc = subprocess.run(["git", "push", "origin", "main"], cwd=BASE, capture_output=True, text=True)
            if push_proc.returncode == 0:
                print(f"  Successfully pushed {ahead_count} commit(s) to GitHub (origin/main)!")
            else:
                push_proc2 = subprocess.run(["git", "push"], cwd=BASE, capture_output=True, text=True)
                if push_proc2.returncode == 0:
                    print("  Successfully pushed updated project files to GitHub!")
                else:
                    print(f"  WARNING: Git push failed:\n{push_proc.stderr or push_proc.stdout or push_proc2.stderr}")
        else:
            print("  Already up-to-date with origin/main. Nothing to push.")
    except Exception as e:
        print(f"  WARNING: Auto git push encountered an error: {e}")

print("=" * 60)
print(f"  DASHBOARD GENERATION COMPLETE! Total Cases: {len(df_enriched)}")
print("=" * 60)
