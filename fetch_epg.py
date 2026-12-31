from datetime import datetime, timedelta, timezone
import shutil
import importlib
import json
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from selenium import webdriver
from selenium.webdriver.safari.options import Options

BASE_DIR = Path(__file__).resolve().parent
CHANNELS_FILE = BASE_DIR / "channels.json"
OUTPUT_EPG = BASE_DIR / "1000epg.xml"
BASE_LOGO_URL = "https://raw.githubusercontent.com/PAANMILE/1000-iptv/main/logos"
EPG_MAX_AGE_SECONDS = 6 * 3600  # 6 hours

THAI_ZERO_WIDTH = set("\u0e31\u0e34\u0e35\u0e36\u0e37\u0e38\u0e39\u0e3a\u0e47\u0e48\u0e49\u0e4a\u0e4b\u0e4c\u0e4d\u0e4e")

def pad_display(text, width=26):
    vis_len = sum(0 if (unicodedata.combining(c) or c in THAI_ZERO_WIDTH) else 1 for c in text)
    return text + " " * max(0, width - vis_len)

def is_epg_fresh():
    """EPG ถือว่ายังใหม่ ถ้าสร้างไว้ไม่เกิน EPG_MAX_AGE_SECONDS (อ่านเวลาจาก <tv date="...">)
    ใช้ mtime ของไฟล์ไม่ได้ เพราะ update_channels.command clone repo ใหม่ทุกครั้ง"""
    if not OUTPUT_EPG.exists() or OUTPUT_EPG.stat().st_size < 500:
        return False
    try:
        root = ET.parse(OUTPUT_EPG).getroot()
        generated = datetime.strptime((root.attrib.get("date") or "").strip(), "%Y%m%d%H%M%S %z")
        age = (datetime.now(timezone.utc) - generated).total_seconds()
        return 0 <= age < EPG_MAX_AGE_SECONDS
    except Exception:
        return False

def load_previous_epg():
    """อ่าน EPG เดิม แยกตาม channel id → (channel element, [programmes]) ไว้ใช้แทนช่องที่ดึงใหม่ไม่สำเร็จ"""
    previous = {}
    if not OUTPUT_EPG.exists():
        return previous
    try:
        root = ET.parse(OUTPUT_EPG).getroot()
    except Exception:
        return previous
    for ch_elem in root.findall("channel"):
        previous[ch_elem.get("id", "")] = [ch_elem, []]
    for prog in root.findall("programme"):
        cid = prog.get("channel", "")
        previous.setdefault(cid, [None, []])[1].append(prog)
    return previous

def _epg_url_for(ch):
    # ช่อง YouTube ไม่มี epg_url แยก → ใช้ลิงก์ช่องจาก url เพื่อดึงชื่อรายการที่กำลังไลฟ์
    if ch.get("epg_url"):
        return ch["epg_url"]
    if ch.get("epg_fetcher") == "youtube_live":
        return ch.get("url") or None
    return None

def _fetch_single_http_channel(idx, ch):
    name = ch["name"]
    tvg_id = ch.get("tvg_id", "")
    fetcher_name = ch.get("epg_fetcher")
    logo_file = ch.get("logo", "")
    logo_url = f"{BASE_LOGO_URL}/{logo_file}" if logo_file else ""
    module = importlib.import_module(f"epg_fetchers.{fetcher_name}")
    ch_elem, progs = module.fetch(tvg_id, name, logo_url, epg_url=_epg_url_for(ch))
    return idx, ch_elem, progs

def run(force_update=False, driver=None):
    if not CHANNELS_FILE.exists():
        print("❌ Error: channels.json not found")
        return driver

    if not force_update and is_epg_fresh():
        print("⚡ EPG schedules are valid & up-to-date. Skipping EPG download!")
        return driver

    with open(CHANNELS_FILE, "r", encoding="utf-8") as f:
        channels = json.load(f)

    print("📅 Fetching EPG schedules (Parallel 6 threads)...")
    http_tasks = []
    safari_tasks = []

    for idx, ch in enumerate(channels):
        name = ch["name"]
        tvg_id = ch.get("tvg_id", "")
        fetcher_name = ch.get("epg_fetcher")
        if not fetcher_name or not tvg_id:
            print(f"⚠️  [SKIP]   {pad_display(name)} -> Missing tvg_id or epg_fetcher")
            continue
        module = importlib.import_module(f"epg_fetchers.{fetcher_name}")
        # เปิด Safari เฉพาะตัวดึงที่ประกาศ NEEDS_DRIVER = True ตัวที่เหลือรันพร้อมกันแบบ HTTP
        if getattr(module, "NEEDS_DRIVER", False):
            safari_tasks.append((idx, ch, module))
        else:
            http_tasks.append((idx, ch))

    results_by_idx = {}

    # 1. รันช่อง API / HTML / Cache พร้อมกัน 6 threads
    with ThreadPoolExecutor(max_workers=6) as executor:
        future_map = {executor.submit(_fetch_single_http_channel, idx, ch): (idx, ch) for idx, ch in http_tasks}
        for fut in as_completed(future_map):
            idx, ch = future_map[fut]
            name = ch["name"]
            tvg_id = ch.get("tvg_id", "")
            try:
                _, ch_elem, progs = fut.result()
                results_by_idx[idx] = (ch_elem, progs)
                if progs:
                    print(f"🟢 [LOADED] {pad_display(name)} -> {len(progs)} programme(s) ({tvg_id})")
                else:
                    print(f"🟡 [EMPTY]  {pad_display(name)} -> No schedule found ({tvg_id})")
            except Exception as e:
                print(f"❌ [ERROR]  {pad_display(name)} -> {e}")

    # 2. รันช่องที่ต้องใช้ Safari โดยยืมใช้ driver ตัวเดียวกัน
    own_driver = False
    if safari_tasks:
        if driver is None:
            driver = webdriver.Safari(options=Options())
            own_driver = True
        try:
            for idx, ch, module in safari_tasks:
                name = ch["name"]
                tvg_id = ch.get("tvg_id", "")
                logo_file = ch.get("logo", "")
                logo_url = f"{BASE_LOGO_URL}/{logo_file}" if logo_file else ""
                try:
                    ch_elem, progs = module.fetch(tvg_id, name, logo_url, driver=driver, epg_url=_epg_url_for(ch))
                    results_by_idx[idx] = (ch_elem, progs)
                    if progs:
                        print(f"🟢 [LOADED] {pad_display(name)} -> {len(progs)} programme(s) ({tvg_id})")
                    else:
                        print(f"🟡 [EMPTY]  {pad_display(name)} -> No schedule found ({tvg_id})")
                except Exception as e:
                    print(f"❌ [ERROR]  {pad_display(name)} -> {e}")
        finally:
            if own_driver and driver:
                driver.quit()
                driver = None

    # ช่องที่ดึงใหม่ไม่ได้ (error หรือว่าง) → ใช้รายการเดิมจากไฟล์เก่าแทน ผังรายการจะได้ไม่หาย
    previous = load_previous_epg()
    for idx, ch in enumerate(channels):
        tvg_id = ch.get("tvg_id", "")
        if not ch.get("epg_fetcher") or not tvg_id:
            continue
        ch_elem, progs = results_by_idx.get(idx, (None, []))
        if progs:
            continue
        old_ch, old_progs = previous.get(tvg_id, (None, []))
        old_progs = sanitize_channel_programmes(tvg_id, old_progs) if old_progs else []
        if old_progs:
            print(f"↩️  [REUSE]  {pad_display(ch['name'])} -> Keeping {len(old_progs)} previous programme(s)")
            results_by_idx[idx] = (ch_elem if ch_elem is not None else old_ch, old_progs)

    tz_th = timezone(timedelta(hours=7))
    out_root = ET.Element("tv", {
        "date": datetime.now(tz_th).strftime("%Y%m%d%H%M%S +0700"),
        "generator-info-name": "1000-iptv-EPG",
    })
    all_programmes = []
    channels_with_epg = 0

    for idx in sorted(results_by_idx.keys()):
        ch_elem, progs = results_by_idx[idx]
        if ch_elem is not None:
            out_root.append(ch_elem)
        if progs:
            progs = sanitize_channel_programmes(ch_elem.get("id", "") if ch_elem is not None else "", progs)
            all_programmes.extend(progs)
            channels_with_epg += 1

    for p in all_programmes:
        out_root.append(p)

    tree = ET.ElementTree(out_root)
    ET.indent(tree, space="  ")
    tree.write(OUTPUT_EPG, encoding="utf-8", xml_declaration=True)

    print(f"\n🎉 Saved EPG to: {OUTPUT_EPG} ({channels_with_epg}/{len(channels)} channels with schedules, {len(all_programmes)} total programmes)")
    return driver


def sanitize_channel_programmes(tvg_id, programmes):
    """กลไก 2 & 3: ตัดรายการเก่ากว่าเมื่อวาน 00:00, ตัดซ้ำ, เรียงเวลา และแก้เวลาซ้อนทับ (Overlap)"""
    tz_th = timezone(timedelta(hours=7))
    cutoff_dt = (datetime.now(tz_th) - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

    parsed = []
    seen = set()
    for p in programmes:
        st_str = (p.get("start") or "").strip()
        sp_str = (p.get("stop") or "").strip()
        t_el = p.find("title")
        title = (t_el.text or "").strip() if t_el is not None else ""
        if not (st_str and sp_str and title):
            continue
        try:
            dt_start = datetime.strptime(st_str, "%Y%m%d%H%M%S %z")
            dt_stop = datetime.strptime(sp_str, "%Y%m%d%H%M%S %z")
        except Exception:
            continue

        # ตัดรายการที่เวลาผิดปกติหรือจบไปก่อนเมื่อวาน 00:00 น.
        if dt_stop <= dt_start or dt_stop <= cutoff_dt:
            continue

        # ตัดรายการซ้ำ (เวลาเริ่ม + ชื่อรายการเดียวกัน)
        dedup_key = (dt_start, title)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        parsed.append([dt_start, dt_stop, p])

    # เรียงตามเวลาเริ่มจากน้อยไปมาก
    parsed.sort(key=lambda x: x[0])

    # แก้เวลาซ้อนทับ (ถ้า prev_stop > curr_start ให้ปรับ prev_stop = curr_start)
    cleaned = []
    for i, (dt_start, dt_stop, p) in enumerate(parsed):
        if i + 1 < len(parsed):
            next_start = parsed[i + 1][0]
            if dt_stop > next_start:
                dt_stop = next_start
        if dt_stop <= dt_start:
            continue
        p.set("start", dt_start.strftime("%Y%m%d%H%M%S +0700"))
        p.set("stop", dt_stop.strftime("%Y%m%d%H%M%S +0700"))
        cleaned.append(p)

    return cleaned

def main():
    run(force_update="--force" in sys.argv, driver=None)

if __name__ == "__main__":
    if "--force" in sys.argv:
        shutil.rmtree("epg_cache", ignore_errors=True)
    main()
