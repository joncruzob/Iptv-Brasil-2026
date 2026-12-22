#!/usr/bin/env python3
"""Gera epg.xml, epg.xml.gz e Canais.m3u (TV ao vivo BR unificada e sem links mortos).

Fontes de canais brasileiros ao vivo (deduplicados por URL):
1. Canais.m3u8.gz filtrado contra deadlist.json (preserva CANAIS: FILMES E SERIES,
   que o build.py descarta de data/live/*.json).
2. Categorias BR ao vivo em data/catalog.json + data/live/*.json (CanaisBR01..04,
   MobTV-Extra e LAME | BRAZIL VIP ja processados pelo health-check).

Exclui links mortos (deadlist.json), URLs VOD (/series/, /movie/, .mp4/.mkv/.avi),
categorias estrangeiras, malhacao (episodios VOD), radios-fm e adultos (opcional via
INCLUDE_ADULT=1).

Alinha 100% dos canais casados com os feeds XMLTV abertos (epgshare01 BR1/BR2),
preserva sinopses (<desc>), subtitulos (<sub-title>), categorias (<category>) e icones
(<icon>), e emite todos os <channel> antes de todos os <programme> (DTD XMLTV estrito).

Sem dependencias externas (apenas stdlib Python 3.12).
"""
from __future__ import annotations

import calendar
import gzip
import io
import json
import os
import re
import sys
import tempfile
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Sequence, Set, Tuple

FEEDS: List[str] = [
    "https://epgshare01.online/epgshare01/epg_ripper_BR1.xml.gz",
    "https://epgshare01.online/epgshare01/epg_ripper_BR2.xml.gz",
]

GZ_M3U_PATH = os.environ.get("GZ_M3U_PATH", "Canais.m3u8.gz")
DATA_DIR = os.environ.get("DATA_DIR", "data")
DEADLIST_PATH = os.environ.get("DEADLIST_PATH", "deadlist.json")
INCLUDE_ADULT = os.environ.get("INCLUDE_ADULT", "0") == "1"

OUT_M3U_PATH = os.environ.get("OUT_M3U_PATH", "Canais.m3u")
XML_PATH = os.environ.get("XML_PATH", "epg.xml")
XML_GZ_PATH = os.environ.get("XML_GZ_PATH", "epg.xml.gz")
EPG_RAW_URL = os.environ.get(
    "EPG_RAW_URL",
    "https://raw.githubusercontent.com/joncruzob/Iptv-Brasil-2026/main/epg.xml.gz",
)

WINDOW_BACK = int(os.environ.get("EPG_WINDOW_BACK", str(2 * 3600)))
WINDOW_FWD = int(os.environ.get("EPG_WINDOW_FWD", str(48 * 3600)))
USER_AGENT = "Mozilla/5.0 (Iptv-Brasil-2026 XMLTV builder)"

_SUP_RE = re.compile(r"[¹²³]")
_COUNTRY_PREFIX_RE = re.compile(r"^[a-z]{2}:\s*")
_CITY_UF_PREFIX_RE = re.compile(r"^[a-z0-9 ]+/[a-z]{2}\b")
_CODEC_RE = re.compile(
    r"\b(h\.?\s*265|h\.?\s*264|hevc|fhd|uhd|hd|sd|4k|alt|backup|\d+fps|265)\b",
    re.IGNORECASE,
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9 ]")
_SPACES_RE = re.compile(r"\s+")
_XMLTV_TIME_RE = re.compile(r"^(\d{14})\s*([+-]\d{4})?$")
_TVG_NAME_RE = re.compile(r'tvg-name="([^"]*)"')
_TVG_LOGO_RE = re.compile(r'tvg-logo="([^"]*)"')
_GROUP_TITLE_RE = re.compile(r'group-title="([^"]*)"')

_BR_EXTRA_SLUGS = frozenset({"lame-brazil-vip", "a-fazenda-18", "ppv"})
_VOD_EXTS = (".mp4", ".mkv", ".avi")

# Aliases: chave normalizada da M3U -> chave(s) preferida(s) nos feeds BR1/BR2.
ALIASES: Dict[str, Tuple[str, ...]] = {
    "a e": ("a and e",),
    "baby": ("baby tv",),
    "discovery": ("discovery channel", "discovery"),
    "life time": ("lifetime",),
    "nat geo": ("national geographic",),
    "nat geo wild": ("national geographic wild",),
    "rede tv": ("rede tv", "redetv"),
    "globo news": ("globonews", "globo news"),
    "id investigacao discovery": ("id",),
    "investigacao discovery": ("id",),
    "jovem pan": ("jovem pan news",),
    "discovery tlc": ("tlc",),
    "tv aparecida": ("tv aparecida aberta", "tv aparecida espelho"),
    "warner": ("warner channel",),
    "history": ("the history channel", "history channel", "history"),
    "sony": ("sony", "sony channel"),
    "universal": ("universal tv", "universal channel"),
    "paramount": ("paramount network", "paramount channel"),
    "e": ("e entertainment television", "e"),
    "cultura": ("tv cultura", "cultura"),
    "gazeta": ("tv gazeta", "gazeta"),
    "rit": ("rit tv",),
    "playboy": ("playboy tv", "playboy"),
    "polishop": ("polishop tv", "polishop"),
    "shoptime": ("shoptime tv", "shoptime"),
    "bloomberg": ("bloomberg tv", "bloomberg"),
    "premiere": ("premiere clubes",),
    "premiere 1": ("premiere clubes",),
}

# (start, stop, title, subtitle, desc, category)
Programme = Tuple[int, int, str, str, str, str]


def _strip_accents(text: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFD", text)
        if unicodedata.category(ch) != "Mn"
    )


def norm(name: str) -> str:
    """Normaliza nome de canal preservando 'canal brasil' e removendo codecs/qualidade."""
    s = _strip_accents(name or "").lower()
    s = _SUP_RE.sub(" ", s)
    s = _COUNTRY_PREFIX_RE.sub("", s)
    s = _CITY_UF_PREFIX_RE.sub("", s)
    s = s.replace("&", " and ")
    # Remove codecs/qualidades ANTES de trocar '.' por espaco (corrige H.265 / H.264).
    s = _CODEC_RE.sub(" ", s)
    s = s.replace(".", " ")
    s = _NON_ALNUM_RE.sub(" ", s)
    s = _SPACES_RE.sub(" ", s).strip()

    # Correcoes de typos conhecidos presentes em Canais.m3u8.gz.
    s = s.replace("netwoork", "network")
    s = s.replace("toonscast", "tooncast")
    s = re.sub(r"\bhome and healt$", "home and health", s)
    return s


def make_canonical_id(epg_key: str) -> str:
    """Converte chave normalizada em ID XMLTV ASCII estavel (ex.: 'a-and-e.br')."""
    slug = re.sub(r"[^a-z0-9]+", "-", (epg_key or "").lower()).strip("-")
    return f"{slug}.br" if slug else "unknown.br"


def parse_xmltv_time(value: str) -> Optional[int]:
    """Converte timestamp XMLTV ('YYYYMMDDHHMMSS +0000') para epoch UTC."""
    s = (value or "").strip()
    m = _XMLTV_TIME_RE.match(s)
    if not m:
        return None
    try:
        tm = time.strptime(m.group(1), "%Y%m%d%H%M%S")
    except ValueError:
        return None
    epoch = int(calendar.timegm(tm))
    tz = m.group(2)
    if tz:
        sign = 1 if tz[0] == "+" else -1
        offset = sign * (int(tz[1:3]) * 3600 + int(tz[3:5]) * 60)
        epoch -= offset
    return epoch


def format_xmltv_time(epoch: int) -> str:
    """Formata epoch UTC para padrao XMLTV ('YYYYMMDDHHMMSS +0000')."""
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(int(epoch)))


def is_vod_url(url: str) -> bool:
    """Identifica URLs de filmes/series (VOD) que nao sao TV ao vivo."""
    ul = (url or "").strip().lower()
    if "/series/" in ul or "/movie/" in ul:
        return True
    path_only = ul.split("?", 1)[0].split("#", 1)[0]
    return path_only.endswith(_VOD_EXTS)


def is_br_live_slug(slug: str, include_adult: bool = False) -> bool:
    """Seleciona apenas categorias brasileiras de TV ao vivo em data/catalog.json."""
    s = (slug or "").strip().lower()
    if not s:
        return False
    if s.startswith("canais-") or s.startswith("abertos-"):
        return True
    if s in _BR_EXTRA_SLUGS:
        return True
    if include_adult and s == "z-canais-adultos":
        return True
    return False


def load_deadlist(path: str) -> Set[str]:
    """Carrega conjunto de URLs mortas de deadlist.json."""
    if not path or not os.path.isfile(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("dead", []) if isinstance(data, dict) else []
        return {str(u).strip() for u in raw if u}
    except Exception:
        return set()


def _sanitize_attr(value: str) -> str:
    return (value or "").replace("\r", " ").replace("\n", " ").replace('"', "'").strip()


def _extract_extinf_fields(line: str) -> Dict[str, str]:
    nm = _TVG_NAME_RE.search(line)
    lm = _TVG_LOGO_RE.search(line)
    gm = _GROUP_TITLE_RE.search(line)
    name = nm.group(1).strip() if nm and nm.group(1).strip() else ""
    if not name and "," in line:
        name = line.rsplit(",", 1)[1].strip()
    return {
        "name": name,
        "logo": lm.group(1).strip() if lm else "",
        "group": gm.group(1).strip() if gm and gm.group(1).strip() else "CANAIS: GERAL",
    }


def _group_sort_key(ch: dict) -> Tuple[int, str, str, str]:
    g = ch.get("group", "")
    if g.startswith("CANAIS:"):
        prio = 0
    elif g.startswith("Abertos ·"):
        prio = 1
    else:
        prio = 2
    return (prio, g.lower(), ch.get("name", "").lower(), ch.get("url", ""))


def collect_br_channels(
    gz_m3u_path: str,
    data_dir: str,
    dead_urls: Set[str],
    include_adult: bool = False,
) -> Tuple[List[dict], Dict[str, int]]:
    """Agrega canais ao vivo brasileiros vivos de Canais.m3u8.gz e data/live/*.json."""
    seen_urls: Set[str] = set()
    channels: List[dict] = []
    from_m3u_gz = 0
    from_data_live = 0
    dead_skipped = 0

    # Fonte 1: Canais.m3u8.gz (resgata CANAIS: FILMES E SERIES ✨ fora de data/live).
    if gz_m3u_path and os.path.isfile(gz_m3u_path):
        with gzip.open(gz_m3u_path, "rt", encoding="utf-8", errors="replace") as f:
            cur: Optional[Dict[str, str]] = None
            for raw_line in f:
                line = raw_line.strip()
                if line.startswith("#EXTINF"):
                    cur = _extract_extinf_fields(line)
                elif line.startswith(("http://", "https://")) and cur is not None:
                    url = line
                    name = cur["name"]
                    if url in dead_urls:
                        dead_skipped += 1
                    elif name and not is_vod_url(url) and url not in seen_urls:
                        seen_urls.add(url)
                        channels.append({
                            "name": name,
                            "logo": cur["logo"],
                            "group": cur["group"],
                            "url": url,
                        })
                        from_m3u_gz += 1
                    cur = None

    # Fonte 2: data/catalog.json + data/live/<slug>.json (categorias BR ao vivo).
    catalog_path = os.path.join(data_dir, "catalog.json") if data_dir else ""
    if catalog_path and os.path.isfile(catalog_path):
        with open(catalog_path, "r", encoding="utf-8") as f:
            catalog = json.load(f)
        for cat_entry in catalog.get("live", []):
            slug = str(cat_entry.get("slug", "")).strip()
            if not is_br_live_slug(slug, include_adult=include_adult):
                continue
            label = str(cat_entry.get("label", slug)).strip() or slug
            live_file = os.path.join(data_dir, "live", f"{slug}.json")
            if not os.path.isfile(live_file):
                continue
            try:
                with open(live_file, "r", encoding="utf-8") as f:
                    items = json.load(f)
            except Exception:
                continue
            for it in items:
                url = str(it.get("u") or "").strip()
                name = str(it.get("t") or "").strip()
                logo = str(it.get("l") or "").strip()
                if not url or not name:
                    continue
                if url in dead_urls:
                    dead_skipped += 1
                    continue
                if is_vod_url(url) or url in seen_urls:
                    continue
                seen_urls.add(url)
                channels.append({
                    "name": name,
                    "logo": logo,
                    "group": label,
                    "url": url,
                })
                from_data_live += 1

    channels.sort(key=_group_sort_key)
    meta = {
        "from_m3u_gz": from_m3u_gz,
        "from_data_live": from_data_live,
        "dead_skipped": dead_skipped,
        "total_groups": len({c["group"] for c in channels}),
    }
    return channels, meta


def _has_progs(epg_channels: Dict[str, dict], key: str) -> bool:
    entry = epg_channels.get(key)
    return bool(entry and entry.get("progs"))


def resolve_epg_key(norm_name: str, epg_channels: Dict[str, dict]) -> Optional[str]:
    """Resolve uma chave normalizada de M3U para uma chave com programas no EPG.

    Ordem: (1) exato, (2) ALIASES, (3) sem espacos, (4) ajuste prefixo/sufixo 'tv',
    (5) fallback regional limitado para redes abertas brasileiras.
    Nunca utiliza o tvg-id bruto da M3U (evita mapeamentos errados da origem).
    """
    if not norm_name:
        return None

    candidates: List[str] = [norm_name]
    if norm_name in ALIASES:
        candidates.extend(ALIASES[norm_name])

    # (1) e (2): exato e aliases
    for cand in candidates:
        if _has_progs(epg_channels, cand):
            return cand

    # (3): sem espacos (ex.: 'life time' <-> 'lifetime', 'globo news' <-> 'globonews')
    nospace_map: Dict[str, str] = {}
    for k in epg_channels:
        if _has_progs(epg_channels, k):
            ns = k.replace(" ", "")
            nospace_map.setdefault(ns, k)
    for cand in candidates:
        hit = nospace_map.get(cand.replace(" ", ""))
        if hit:
            return hit

    # (4): adiciona/remove 'tv' como prefixo ou sufixo
    tv_variants: List[str] = []
    if norm_name.startswith("tv "):
        base = norm_name[3:].strip()
        if base:
            tv_variants.extend([base, f"{base} tv"])
    elif norm_name.endswith(" tv"):
        base = norm_name[:-3].strip()
        if base:
            tv_variants.extend([base, f"tv {base}"])
    else:
        tv_variants.extend([f"tv {norm_name}", f"{norm_name} tv"])

    for tv_cand in tv_variants:
        if _has_progs(epg_channels, tv_cand):
            return tv_cand
        if tv_cand in ALIASES:
            for a_cand in ALIASES[tv_cand]:
                if _has_progs(epg_channels, a_cand):
                    return a_cand
        hit = nospace_map.get(tv_cand.replace(" ", ""))
        if hit:
            return hit

    # (5): fallback regional seguro para redes abertas brasileiras
    regional_target: Optional[Tuple[str, ...]] = None
    if norm_name.startswith("band ") and "news" not in norm_name and "sports" not in norm_name:
        regional_target = ("band",)
    elif norm_name.startswith("sbt ") and "news" not in norm_name:
        regional_target = ("sbt",)
    elif norm_name.startswith("record ") and "news" not in norm_name:
        regional_target = ("record", "record tv")
    elif norm_name.startswith("globo ") and "news" not in norm_name and "play" not in norm_name:
        regional_target = ("globo",)
    elif norm_name.startswith("cultura "):
        regional_target = ("tv cultura", "cultura")

    if regional_target:
        for target in regional_target:
            if _has_progs(epg_channels, target):
                return target

    return None


def _clean_text(value: Optional[str]) -> str:
    return (value or "").strip()


def _prog_richness(prog: Programme) -> int:
    """Pontuacao para escolher o registro com mais metadados em duplicatas."""
    _, _, _, subtitle, desc, category = prog
    return (4 if desc else 0) + (2 if subtitle else 0) + (1 if category else 0)


def parse_xmltv_feed(
    xml_bytes: bytes,
    lo: int,
    hi: int,
    store: Optional[Dict[str, dict]] = None,
) -> Tuple[Dict[str, dict], int, int]:
    """Faz parse de um feed XMLTV e mescla em `store` (preservando metadados mais ricos).

    Retorna `(store, qtd_canais_feed, qtd_programas_na_janela)`.
    """
    if store is None:
        store = {}

    root = ET.fromstring(xml_bytes)
    id2key: Dict[str, str] = {}

    for ch in root.findall("channel"):
        xml_id = _clean_text(ch.get("id"))
        if not xml_id:
            continue
        dn = _clean_text(ch.findtext("display-name"))
        key = norm(dn) if dn else norm(xml_id)
        if not key:
            continue
        id2key[xml_id] = key
        entry = store.setdefault(
            key,
            {"display_name": "", "icon": "", "progs_map": {}, "progs": []},
        )
        if not entry["display_name"] and dn:
            # Remove prefixo 'Cidade/UF  ' do display-name padrao do epgshare01.
            cleaned_dn = re.sub(r"^[A-Za-zÀ-ÿ0-9 ]+/[A-Z]{2}\s+", "", dn).strip()
            entry["display_name"] = cleaned_dn or dn
        icon_el = ch.find("icon")
        if not entry["icon"] and icon_el is not None:
            src = _clean_text(icon_el.get("src"))
            if src:
                entry["icon"] = src

    kept = 0
    for pr in root.findall("programme"):
        key = id2key.get(_clean_text(pr.get("channel")))
        if not key:
            continue
        st = parse_xmltv_time(pr.get("start") or "")
        if st is None:
            continue
        sp = parse_xmltv_time(pr.get("stop") or "")
        if sp is None:
            sp = st + 1800
        if sp < lo or st > hi:
            continue
        title = _clean_text(pr.findtext("title"))
        if not title:
            continue
        subtitle = _clean_text(pr.findtext("sub-title"))
        desc = _clean_text(pr.findtext("desc"))
        category = _clean_text(pr.findtext("category"))

        prog: Programme = (st, sp, title, subtitle, desc, category)
        progs_map: Dict[Tuple[int, int, str], Programme] = store[key]["progs_map"]
        dedup_key = (st, sp, title)
        prev = progs_map.get(dedup_key)
        if prev is None or _prog_richness(prog) > _prog_richness(prev):
            progs_map[dedup_key] = prog
        kept += 1

    for entry in store.values():
        entry["progs"] = sorted(entry["progs_map"].values(), key=lambda p: (p[0], p[1], p[2]))

    return store, len(id2key), kept


def fetch_feed(url: str, timeout: int = 90) -> bytes:
    """Baixa feed XMLTV (descompactando automaticamente se terminar em .gz)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    raw = urllib.request.urlopen(req, timeout=timeout).read()
    if url.endswith(".gz"):
        raw = gzip.decompress(raw)
    return raw


def _atomic_write_bytes(path: str, data: bytes) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", dir=directory)
    try:
        with os.fdopen(fd, "wb") as tf:
            tf.write(data)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def _atomic_write_xml_gz(path: str, xml_bytes: bytes) -> None:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9, mtime=0) as gz:
        gz.write(xml_bytes)
    _atomic_write_bytes(path, buf.getvalue())


def _file_nonempty(path: str) -> bool:
    return os.path.isfile(path) and os.path.getsize(path) > 0


def build_outputs(
    epg_channels: Dict[str, dict],
    channels: Sequence[dict],
    xml_path: str = XML_PATH,
    xml_gz_path: str = XML_GZ_PATH,
    out_m3u_path: str = OUT_M3U_PATH,
    epg_raw_url: str = EPG_RAW_URL,
) -> Dict[str, int]:
    """Alinha lista de canais BR com o EPG e grava epg.xml, epg.xml.gz e Canais.m3u."""
    out_lines: List[str] = [f'#EXTM3U url-tvg="{epg_raw_url}" x-tvg-url="{epg_raw_url}"']
    active: Dict[str, dict] = {}
    extinf_total = 0
    extinf_matched = 0

    for ch in channels:
        raw_name = _sanitize_attr(ch.get("name", ""))
        raw_logo = _sanitize_attr(ch.get("logo", ""))
        raw_group = _sanitize_attr(ch.get("group", "CANAIS: GERAL")) or "CANAIS: GERAL"
        url = (ch.get("url") or "").strip()
        if not raw_name or not url:
            continue

        extinf_total += 1
        epg_key = resolve_epg_key(norm(raw_name), epg_channels)
        if epg_key:
            cid = make_canonical_id(epg_key)
            extinf_matched += 1
            info = active.setdefault(
                cid,
                {
                    "epg_key": epg_key,
                    "display_names": set(),
                    "icon": epg_channels[epg_key].get("icon", ""),
                },
            )
            info["display_names"].add(raw_name)
            if not info["icon"] and raw_logo:
                info["icon"] = raw_logo
        else:
            cid = ""

        out_lines.append(
            f'#EXTINF:-1 tvg-id="{cid}" tvg-name="{raw_name}" '
            f'tvg-logo="{raw_logo}" group-title="{raw_group}",{raw_name}'
        )
        out_lines.append(url)

    if not active:
        return {
            "channels": 0,
            "programmes": 0,
            "with_desc": 0,
            "extinf_total": extinf_total,
            "extinf_matched": 0,
            "xml_bytes": 0,
            "gz_bytes": 0,
            "m3u_bytes": 0,
        }

    # Constroi XMLTV estritamente valido: TODOS os <channel> antes de TODOS os <programme>.
    tv = ET.Element(
        "tv",
        {
            "generator-info-name": "Iptv-Brasil-2026-XMLTV",
            "generator-info-url": "https://github.com/joncruzob/Iptv-Brasil-2026",
        },
    )

    sorted_cids = sorted(active.keys())

    # Loop 1: todos os <channel>
    for cid in sorted_cids:
        info = active[cid]
        epg_key = info["epg_key"]
        ch_el = ET.SubElement(tv, "channel", {"id": cid})
        primary_dn = epg_channels[epg_key].get("display_name") or epg_key
        ET.SubElement(ch_el, "display-name", {"lang": "pt"}).text = primary_dn
        seen_lower = {primary_dn.lower()}
        for alias_dn in sorted(info["display_names"]):
            if alias_dn.lower() not in seen_lower:
                ET.SubElement(ch_el, "display-name", {"lang": "pt"}).text = alias_dn
                seen_lower.add(alias_dn.lower())
        if info["icon"]:
            ET.SubElement(ch_el, "icon", {"src": info["icon"]})

    # Loop 2: todos os <programme>
    prog_total = 0
    with_desc = 0
    for cid in sorted_cids:
        epg_key = active[cid]["epg_key"]
        for st, sp, title, subtitle, desc, category in epg_channels[epg_key]["progs"]:
            prog_el = ET.SubElement(
                tv,
                "programme",
                {
                    "start": format_xmltv_time(st),
                    "stop": format_xmltv_time(sp),
                    "channel": cid,
                },
            )
            ET.SubElement(prog_el, "title", {"lang": "pt"}).text = title
            if subtitle:
                ET.SubElement(prog_el, "sub-title", {"lang": "pt"}).text = subtitle
            if desc:
                ET.SubElement(prog_el, "desc", {"lang": "pt"}).text = desc
                with_desc += 1
            if category:
                ET.SubElement(prog_el, "category", {"lang": "pt"}).text = category
            prog_total += 1

    tree = ET.ElementTree(tv)
    ET.indent(tree, space="  ", level=0)
    xml_buf = io.BytesIO()
    tree.write(xml_buf, encoding="utf-8", xml_declaration=True)
    xml_bytes = xml_buf.getvalue()
    m3u_bytes = ("\n".join(out_lines) + "\n").encode("utf-8")

    _atomic_write_bytes(xml_path, xml_bytes)
    _atomic_write_xml_gz(xml_gz_path, xml_bytes)
    _atomic_write_bytes(out_m3u_path, m3u_bytes)

    return {
        "channels": len(sorted_cids),
        "programmes": prog_total,
        "with_desc": with_desc,
        "extinf_total": extinf_total,
        "extinf_matched": extinf_matched,
        "xml_bytes": os.path.getsize(xml_path),
        "gz_bytes": os.path.getsize(xml_gz_path),
        "m3u_bytes": os.path.getsize(out_m3u_path),
    }


def main(feeds: Optional[Sequence[str]] = None) -> int:
    dead_urls = load_deadlist(DEADLIST_PATH)
    channels, meta = collect_br_channels(
        gz_m3u_path=GZ_M3U_PATH,
        data_dir=DATA_DIR,
        dead_urls=dead_urls,
        include_adult=INCLUDE_ADULT,
    )
    if not channels:
        print(
            f"ERRO: nenhum canal BR encontrado em {GZ_M3U_PATH} ou {DATA_DIR}/live.",
            file=sys.stderr,
            flush=True,
        )
        return 1

    print(
        f"Canais BR vivos coletados: {len(channels)} ({meta['total_groups']} grupos) | "
        f"Canais.m3u8.gz={meta['from_m3u_gz']} | data/live={meta['from_data_live']} | "
        f"mortos ignorados={meta['dead_skipped']}",
        flush=True,
    )

    now = int(time.time())
    lo = now - WINDOW_BACK
    hi = now + WINDOW_FWD

    epg_channels: Dict[str, dict] = {}
    for url in (feeds if feeds is not None else FEEDS):
        try:
            raw_xml = fetch_feed(url)
            _, n_ch, n_pr = parse_xmltv_feed(raw_xml, lo, hi, store=epg_channels)
            print(
                f"{url.rsplit('/', 1)[-1]}: canais={n_ch} programas_na_janela={n_pr}",
                flush=True,
            )
        except Exception as exc:
            print(f"FALHA ao processar {url}: {exc}", file=sys.stderr, flush=True)

    stats = build_outputs(
        epg_channels=epg_channels,
        channels=channels,
        xml_path=XML_PATH,
        xml_gz_path=XML_GZ_PATH,
        out_m3u_path=OUT_M3U_PATH,
        epg_raw_url=EPG_RAW_URL,
    )

    if stats["channels"] == 0:
        if _file_nonempty(XML_PATH):
            print(
                "AVISO: nenhum canal casado — preservando epg.xml / epg.xml.gz anteriores.",
                file=sys.stderr,
                flush=True,
            )
            return 0
        print(
            "ERRO: nenhum canal casado e nao existe epg.xml anterior.",
            file=sys.stderr,
            flush=True,
        )
        return 1

    pct_m3u = (stats["extinf_matched"] / stats["extinf_total"] * 100.0) if stats["extinf_total"] else 0.0
    pct_desc = (stats["with_desc"] / stats["programmes"] * 100.0) if stats["programmes"] else 0.0
    print(
        f"EPG XMLTV gerado: {stats['channels']} canais | "
        f"Canais.m3u alinhado: {stats['extinf_matched']}/{stats['extinf_total']} ({pct_m3u:.1f}%) | "
        f"programas: {stats['programmes']} ({pct_desc:.1f}% com sinopse) | "
        f"{OUT_M3U_PATH}={stats['m3u_bytes'] // 1024} KB | "
        f"{XML_PATH}={stats['xml_bytes'] // 1024} KB | {XML_GZ_PATH}={stats['gz_bytes'] // 1024} KB",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
