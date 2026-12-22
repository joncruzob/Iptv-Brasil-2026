import json
import glob
import os
import re
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

json_path = "data/epg.json"
xml_path = "epg.xml"

if not os.path.exists(json_path):
    print("Arquivo data/epg.json não encontrado.")
    exit(0)

with open(json_path, "r", encoding="utf-8") as f:
    payload = json.load(f)

channels_data = payload.get("ch", {})

# Mesma normalização do build_epg.py para mapear os nomes originais das listas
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

# Coleta todos os nomes originais dos canais (ex: "Globo HD", "ESPN 2")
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

count_ch = 0
count_pr = 0

for ch_key, progs in channels_data.items():
    if not progs:
        continue
    
    channel_el = ET.SubElement(tv, "channel", {"id": ch_key})
    ET.SubElement(channel_el, "display-name").text = ch_key
    
    # Adiciona os nomes exatos da lista M3U para o iBPlayer casar automaticamente
    for rname in sorted(orig_names.get(ch_key, [])):
        if rname.lower() != ch_key.lower():
            ET.SubElement(channel_el, "display-name").text = rname
            
    count_ch += 1
    
    for p in progs:
        if len(p) >= 3:
            st, sp, title = p[0], p[1], p[2]
            prog_el = ET.SubElement(tv, "programme", {
                "start": fmt_epoch(st),
                "stop": fmt_epoch(sp),
                "channel": ch_key
            })
            ET.SubElement(prog_el, "title", {"lang": "pt"}).text = str(title)
            count_pr += 1

tree = ET.ElementTree(tv)
ET.indent(tree, space="  ", level=0)
tree.write(xml_path, encoding="utf-8", xml_declaration=True)
print(f"epg.xml gerado com sucesso: {count_ch} canais e {count_pr} programas!")
