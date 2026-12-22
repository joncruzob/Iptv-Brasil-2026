import json
import os
import xml.etree.ElementTree as ET
from datetime import datetime

json_path = "data/epg.json"
xml_path = "epg.xml"

if not os.path.exists(json_path):
    print("Arquivo data/epg.json não encontrado.")
    exit(0)

with open(json_path, "r", encoding="utf-8") as f:
    data = json.load(f)

tv = ET.Element("tv", {"generator-info-name": "Iptv-Brasil-2026-XMLTV"})

def format_xmltv_time(ts):
    try:
        if isinstance(ts, (int, float)):
            dt = datetime.utcfromtimestamp(ts)
        else:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return dt.strftime("%Y%m%d%H%M%S +0000")
    except Exception:
        return "20260101000000 +0000"

items = data.items() if isinstance(data, dict) else enumerate(data)

for ch_id, ch_info in items:
    if not isinstance(ch_info, dict):
        continue
    cid = str(ch_info.get("id", ch_id))
    cname = str(ch_info.get("name", ch_info.get("title", cid)))
    
    channel_el = ET.SubElement(tv, "channel", {"id": cid})
    ET.SubElement(channel_el, "display-name").text = cname
    
    progs = ch_info.get("programs", ch_info.get("epg", []))
    if isinstance(progs, list):
        for p in progs:
            start = format_xmltv_time(p.get("start", p.get("start_time", "")))
            stop = format_xmltv_time(p.get("stop", p.get("end", p.get("end_time", ""))))
            prog_el = ET.SubElement(tv, "programme", {"start": start, "stop": stop, "channel": cid})
            ET.SubElement(prog_el, "title", {"lang": "pt"}).text = str(p.get("title", "Sem título"))
            if p.get("description") or p.get("desc"):
                ET.SubElement(prog_el, "desc", {"lang": "pt"}).text = str(p.get("description") or p.get("desc"))

tree = ET.ElementTree(tv)
ET.indent(tree, space="  ", level=0)
tree.write(xml_path, encoding="utf-8", xml_declaration=True)
print("epg.xml gerado com sucesso!")
