import json
import glob
import gzip
import os
import re
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

json_path = "data/epg.json"
xml_path = "epg.xml"
gz_m3u_path = "Canais.m3u8.gz"
out_m3u_path = "Canais.m3u"
epg_raw_url = "https://githubusercontent.com"

# 1. Gera o epg.xml a partir do data/epg.json
if os.path.exists(json_path):
    with open(json_path, "r", encoding="utf-8") as f:
        payload = json.load(f)

    channels_data = payload.get("ch", {})

    _ACC = lambda s: ''.join(c for c in unicodedata.normalize('NFD', s) if unicodedata.category(c) != 'Mn')
    _QUAL = re.compile(r'\b(fhd|uhd|hd|sd|4k|h\.?265|h\.?264|hevc|alt|backup|²|³|¹|tv|canal)\b')

    def norm(name):
        s = _ACC(name or '').lower()
        s = re.sub(r'^[a-z]{2}:\s*', '', s)
        s = re.sub(r'^[a-z0-9 ]+/[a-z]{2}\b', '', s)
        s = s.replace('.', ' ')
        s = re.sub(r'[^a-z0-9 ]', ' ', s)
        s = _QUAL.sub(' ', s)
        s = re.sub(r'\s+', ' ', s).strip()
        return s

    orig_names = {}
    for f in glob.glob("data/live/*.json"):
        try:
            items = json.load(open(f, encoding="utf-8"))
            for it in items:
                raw_t = (it.get("t") or "").strip()
                k = norm(raw_t)
                if k and raw_t:
                    orig_names.setdefault(k, set()).add(raw_t)
        except Exception:
            continue

    tv = ET.Element("tv", {"generator-info-name": "Iptv-Brasil-2026-XMLTV"})

    def fmt_epoch(ts):
        dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
        return dt.strftime("%Y%m%d%H%M%S +0000")

    for ch_key, progs in channels_data.items():
        if not progs:
            continue
        channel_el = ET.SubElement(tv, "channel", {"id": ch_key})
        ET.SubElement(channel_el, "display-name").text = ch_key
        for rname in sorted(orig_names.get(ch_key, [])):
            if rname.lower() != ch_key.lower():
                ET.SubElement(channel_el, "display-name").text = rname
        for p in progs:
            if len(p) >= 3:
                st, sp, title = p[0], p[1], p[2]
                prog_el = ET.SubElement(tv, "programme", {
                    "start": fmt_epoch(st),
                    "stop": fmt_epoch(sp),
                    "channel": ch_key
                })
                ET.SubElement(prog_el, "title", {"lang": "pt"}).text = str(title)

    tree = ET.ElementTree(tv)
    ET.indent(tree, space="  ", level=0)
    tree.write(xml_path, encoding="utf-8", xml_declaration=True)
    print("epg.xml atualizado.")

# 2. Descompacta Canais.m3u8.gz e injeta url-tvg no topo para o iBPlayer
if os.path.exists(gz_m3u_path):
    with gzip.open(gz_m3u_path, "rt", encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()

    if lines and lines[0].startswith("#EXTM3U"):
        if "url-tvg=" not in lines[0]:
            lines[0] = f'#EXTM3U url-tvg="{epg_raw_url}" x-tvg-url="{epg_raw_url}"'
    else:
        lines.insert(0, f'#EXTM3U url-tvg="{epg_raw_url}" x-tvg-url="{epg_raw_url}"')

    with open(out_m3u_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("Canais.m3u gerado com tag url-tvg!")
