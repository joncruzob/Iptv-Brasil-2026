#!/usr/bin/env python3
"""Gera epg.xml, epg.xml.gz, Canais.m3u e Canais_Rapidos.m3u otimizados.

Fontes de canais brasileiros ao vivo (deduplicados e com vias alternativas):
1. Canais.m3u8.gz filtrado contra deadlist.json (preserva CANAIS: FILMES E SERIES).
2. Categorias BR ao vivo em data/catalog.json + data/live/*.json (CanaisBR01..04,
   MobTV-Extra e LAME | BRAZIL VIP ja processados pelo health-check).
3. Lista(s) externa(s) configuradas em EXTRA_M3U_URLS, lidas em streaming linha a linha
   (ex.: Lista_Unificada_Otimizada_Para_GitHub.m3u8, filtrando apenas TV ao vivo BR).

Otimizacoes aplicadas:
- Probe paralelo de latencia por host (descarta DNS morto/timeout/hosts lentos).
- Zero fontes duplicadas: no maximo 1 melhor stream por (canal, servidor/host),
  priorizando H.264 > H.265/HEVC, HLS (.m3u8) > MPEG-TS (.ts), HD > FHD > SD > 4K,
  evitando tags backup/alt/sobrescritos e escolhendo a menor latencia.
- Vias alternativas de hosts distintos: ate MAX_ALT_PER_CHANNEL (padrao 2) por canal,
  com a 2a via marcada como [Alt 2] e alinhada ao mesmo tvg-id.
- Lista Canais_Rapidos.m3u: apenas 1 via por canal, sem H.265/4K e hosts <= 2000 ms.
- XMLTV estritamente valido (todos os <channel> antes de todos os <programme>),
  com sinopses (<desc>), subtitulos, categorias e icones preservados.

Sem dependencias externas (apenas stdlib Python 3.12).
"""
from __future__ import annotations

import calendar
import concurrent.futures as cf
import gzip
import io
import json
import os
import re
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

FEEDS: List[str] = [
    "https://epgshare01.online/epgshare01/epg_ripper_BR1.xml.gz",
    "https://epgshare01.online/epgshare01/epg_ripper_BR2.xml.gz",
]

_DEFAULT_EXTRA_URLS = [
    "https://raw.githubusercontent.com/joncruzob/iptv-brasileira/refs/heads/main/Lista_Unificada_Otimizada_Para_GitHub.m3u8",
]
_extra_env = os.environ.get("EXTRA_M3U_URLS")
EXTRA_M3U_URLS: List[str] = (
    [u.strip() for u in _extra_env.split(",") if u.strip()]
    if _extra_env is not None
    else list(_DEFAULT_EXTRA_URLS)
)

GZ_M3U_PATH = os.environ.get("GZ_M3U_PATH", "Canais.m3u8.gz")
DATA_DIR = os.environ.get("DATA_DIR", "data")
DEADLIST_PATH = os.environ.get("DEADLIST_PATH", "deadlist.json")
INCLUDE_ADULT = os.environ.get("INCLUDE_ADULT", "0") == "1"

OUT_M3U_PATH = os.environ.get("OUT_M3U_PATH", "Canais.m3u")
OUT_FAST_M3U_PATH = os.environ.get("OUT_FAST_M3U_PATH", "Canais_Rapidos.m3u")
XML_PATH = os.environ.get("XML_PATH", "epg.xml")
XML_GZ_PATH = os.environ.get("XML_GZ_PATH", "epg.xml.gz")
EPG_RAW_URL = os.environ.get(
    "EPG_RAW_URL",
    "https://raw.githubusercontent.com/joncruzob/Iptv-Brasil-2026/main/epg.xml.gz",
)

PROBE_TIMEOUT_SEC = float(os.environ.get("PROBE_TIMEOUT_SEC", "3.5"))
MAX_HOST_LATENCY_MS = float(os.environ.get("MAX_HOST_LATENCY_MS", "3500"))
FAST_HOST_LATENCY_MS = float(os.environ.get("FAST_HOST_LATENCY_MS", "2000"))
PROBE_WORKERS = int(os.environ.get("PROBE_WORKERS", "20"))
PROBE_SAMPLES_PER_HOST = int(os.environ.get("PROBE_SAMPLES_PER_HOST", "2"))
MAX_ALT_PER_CHANNEL = int(os.environ.get("MAX_ALT_PER_CHANNEL", "2"))
SKIP_LATENCY_PROBE = os.environ.get("SKIP_LATENCY_PROBE", "0") == "1"

WINDOW_BACK = int(os.environ.get("EPG_WINDOW_BACK", str(2 * 3600)))
WINDOW_FWD = int(os.environ.get("EPG_WINDOW_FWD", str(48 * 3600)))
USER_AGENT = "Mozilla/5.0 (Iptv-Brasil-2026 XMLTV builder)"
PROBE_UA = "VLC/3.0.20"

_SUP_RE = re.compile(r"[¹²³]")
_ALT_TAG_RE = re.compile(r"\s*\[alt\s*\d+\]\s*", re.IGNORECASE)
_COUNTRY_PREFIX_RE = re.compile(r"^[a-z]{2}:\s*")
_FOREIGN_NAME_PREFIX_RE = re.compile(
    r"^(?:pt|us|usa|uk|es|fr|it|de|ar|tr|pl|nl|ru|ua|ca|mx|cl|pe|co)\s*:\s*",
    re.IGNORECASE,
)
_CITY_UF_PREFIX_RE = re.compile(r"^[a-z0-9 ]+/[a-z]{2}\b")
_CODEC_RE = re.compile(
    r"\b(h\.?\s*265|h\.?\s*264|hevc|fhd|uhd|hd|sd|4k|alt|backup|\d+fps|265)\b",
    re.IGNORECASE,
)
_HEVC_RE = re.compile(r"\b(h\.?\s*265|hevc|265)\b", re.IGNORECASE)
_HEVC_OR_4K_RE = re.compile(r"\b(h\.?\s*265|hevc|265|4k|uhd)\b", re.IGNORECASE)
_HD_RE = re.compile(r"\bhd\b", re.IGNORECASE)
_FHD_RE = re.compile(r"\bfhd\b", re.IGNORECASE)
_UHD_4K_RE = re.compile(r"\b(4k|uhd)\b", re.IGNORECASE)
_BACKUP_RE = re.compile(r"[¹²³]|\b(alt|backup)\b", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9 ]")
_SPACES_RE = re.compile(r"\s+")
_XMLTV_TIME_RE = re.compile(r"^(\d{14})\s*([+-]\d{4})?$")
_TVG_NAME_RE = re.compile(r'tvg-name="([^"]*)"')
_TVG_LOGO_RE = re.compile(r'tvg-logo="([^"]*)"')
_GROUP_TITLE_RE = re.compile(r'group-title="([^"]*)"')

_BR_EXTRA_SLUGS = frozenset({"lame-brazil-vip", "a-fazenda-18", "ppv"})
_VOD_EXTS = (".mp4", ".mkv", ".avi")
_FOREIGN_GROUP_PREFIXES = (
    "usa", "us:", "uk", "arab", "eu ", "eu|", "pt:", "es:", "fr:", "it:",
    "de:", "tr:", "asia", "africa", "exyu", "pl ", "nl ", "russian", "ukraine",
)
_ALLOWED_EXT_GROUP_PREFIXES = (
    "canais:", "canais |", "abertos", "jogos de hoje", "a fazenda",
    "sudamericana", "ppv", "lame | brazil",
)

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


def strip_alt_tag(name: str) -> str:
    """Remove sufixo '[Alt N]' preservando o nome base do canal."""
    return _SPACES_RE.sub(" ", _ALT_TAG_RE.sub(" ", name or "")).strip()


def norm(name: str) -> str:
    """Normaliza nome de canal preservando 'canal brasil' e removendo codecs/qualidade."""
    s = (name or "").lstrip("\ufeff")
    s = _ALT_TAG_RE.sub(" ", s)
    s = _strip_accents(s).lower()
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


def extract_host(url: str) -> str:
    """Extrai host:porta em minusculas de uma URL HTTP(S)."""
    return urllib.parse.urlparse((url or "").strip()).netloc.lower()


def is_vod_url(url: str) -> bool:
    """Identifica URLs de filmes/series (VOD) que nao sao TV ao vivo."""
    ul = (url or "").strip().lower()
    if "/series/" in ul or "/movie/" in ul:
        return True
    path_only = ul.split("?", 1)[0].split("#", 1)[0]
    return path_only.endswith(_VOD_EXTS)


def is_hls_url(url: str) -> bool:
    """Retorna True se a URL apontar para stream HLS (.m3u8)."""
    ul = (url or "").strip().lower().split("?", 1)[0].split("#", 1)[0]
    return ul.endswith(".m3u8") or ".m3u8" in ul


def is_hevc_or_4k(name: str) -> bool:
    """Retorna True para canais H.265/HEVC/265 ou 4K/UHD."""
    return bool(_HEVC_OR_4K_RE.search(name or ""))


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


def is_allowed_external_group(group: str, include_adult: bool = False) -> bool:
    """Filtra grupos de listas M3U externas mantendo apenas TV ao vivo BR."""
    g_raw = (group or "").strip()
    if not g_raw:
        return False
    g = _strip_accents(g_raw).lower()
    if "radio" in g:
        return False
    if not include_adult and ("adulto" in g or "xxx" in g or "18+" in g):
        return False
    if g.startswith(_FOREIGN_GROUP_PREFIXES):
        return False
    if g.startswith("lame |") and "brazil" not in g:
        return False
    if "novela" in g and "novelas globoplay" not in g:
        return False
    is_filmes_e_series_live = (
        "canais: filmes e series" in g or "canais | filmes e series" in g
    )
    if "serie" in g and not (is_filmes_e_series_live or "serie b" in g):
        return False
    if "filme" in g and not is_filmes_e_series_live:
        return False
    return g.startswith(_ALLOWED_EXT_GROUP_PREFIXES)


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


def _extract_extinf_fields(line: str, default_group: str = "CANAIS: GERAL") -> Dict[str, str]:
    nm = _TVG_NAME_RE.search(line)
    lm = _TVG_LOGO_RE.search(line)
    gm = _GROUP_TITLE_RE.search(line)
    name = nm.group(1).strip() if nm and nm.group(1).strip() else ""
    if not name and "," in line:
        name = line.rsplit(",", 1)[1].strip()
    return {
        "name": name,
        "logo": lm.group(1).strip() if lm else "",
        "group": gm.group(1).strip() if gm and gm.group(1).strip() else default_group,
    }


def _group_sort_prio(group: str) -> int:
    gu = (group or "").upper()
    if gu.startswith("CANAIS:") or gu.startswith("CANAIS |"):
        return 0
    if gu.startswith("ABERTOS"):
        return 1
    return 2


def parse_m3u_stream(
    lines_iter: Iterable[str],
    dead_urls: Set[str],
    seen_urls: Set[str],
    include_adult: bool = False,
    filter_group: bool = True,
) -> Tuple[List[dict], int]:
    """Le uma playlist M3U linha a linha (baixo uso de RAM), filtrando VOD/mortos/duplicatas."""
    out: List[dict] = []
    dead_skipped = 0
    cur: Optional[Dict[str, str]] = None

    for i, raw_line in enumerate(lines_iter):
        line = raw_line.strip()
        if i == 0:
            line = line.lstrip("\ufeff")
        if line.startswith("#EXTINF"):
            cur = _extract_extinf_fields(line, default_group="" if filter_group else "CANAIS: GERAL")
        elif line.startswith(("http://", "https://")) and cur is not None:
            url = line
            name = cur["name"]
            logo = cur["logo"]
            group = cur["group"]
            cur = None
            if url in dead_urls:
                dead_skipped += 1
                continue
            if not name or is_vod_url(url) or url in seen_urls:
                continue
            if filter_group:
                if _FOREIGN_NAME_PREFIX_RE.match(name):
                    continue
                if not is_allowed_external_group(group, include_adult=include_adult):
                    continue
            seen_urls.add(url)
            out.append({
                "name": name,
                "logo": logo,
                "group": group or "CANAIS: GERAL",
                "url": url,
            })
    return out, dead_skipped


def fetch_external_m3u_channels(
    url: str,
    dead_urls: Set[str],
    seen_urls: Set[str],
    include_adult: bool = False,
    timeout: int = 30,
) -> Tuple[List[dict], int]:
    """Baixa lista M3U externa em streaming sem carregar o arquivo inteiro na memoria."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            decoded_iter = (raw.decode("utf-8", errors="replace") for raw in resp)
            return parse_m3u_stream(
                decoded_iter,
                dead_urls=dead_urls,
                seen_urls=seen_urls,
                include_adult=include_adult,
                filter_group=True,
            )
    except Exception as exc:
        print(f"FALHA ao ler lista externa {url}: {exc}", file=sys.stderr, flush=True)
        return [], 0


def collect_br_channels(
    gz_m3u_path: str,
    data_dir: str,
    dead_urls: Set[str],
    include_adult: bool = False,
    extra_m3u_urls: Optional[Sequence[str]] = None,
) -> Tuple[List[dict], Dict[str, int]]:
    """Agrega canais ao vivo brasileiros vivos de todas as fontes configuradas."""
    seen_urls: Set[str] = set()
    channels: List[dict] = []
    from_m3u_gz = 0
    from_data_live = 0
    from_external = 0
    dead_skipped = 0

    # Fonte 1: Canais.m3u8.gz (resgata CANAIS: FILMES E SERIES ✨ fora de data/live).
    if gz_m3u_path and os.path.isfile(gz_m3u_path):
        with gzip.open(gz_m3u_path, "rt", encoding="utf-8", errors="replace") as f:
            items, d_skip = parse_m3u_stream(
                f,
                dead_urls=dead_urls,
                seen_urls=seen_urls,
                include_adult=include_adult,
                filter_group=False,
            )
        channels.extend(items)
        from_m3u_gz = len(items)
        dead_skipped += d_skip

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

    # Fonte 3: listas externas em streaming (ex.: Lista_Unificada_Otimizada_Para_GitHub.m3u8).
    for ext_url in (extra_m3u_urls or ()):
        ext_items, ext_dead = fetch_external_m3u_channels(
            ext_url,
            dead_urls=dead_urls,
            seen_urls=seen_urls,
            include_adult=include_adult,
        )
        channels.extend(ext_items)
        from_external += len(ext_items)
        dead_skipped += ext_dead

    meta = {
        "from_m3u_gz": from_m3u_gz,
        "from_data_live": from_data_live,
        "from_external": from_external,
        "dead_skipped": dead_skipped,
        "total_groups": len({c["group"] for c in channels}),
    }
    return channels, meta


def probe_single_url(url: str, timeout: float = PROBE_TIMEOUT_SEC) -> Optional[float]:
    """Testa resposta de uma URL lendo ate 1 KB e retorna latencia em ms (ou None)."""
    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": PROBE_UA})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if not (200 <= status < 400):
                return None
            chunk = resp.read(1024)
            if not chunk:
                return None
        return (time.perf_counter() - t0) * 1000.0
    except Exception:
        return None


def probe_hosts_latency(
    channels: Sequence[dict],
    timeout: float = PROBE_TIMEOUT_SEC,
    max_workers: int = PROBE_WORKERS,
    samples_per_host: int = PROBE_SAMPLES_PER_HOST,
) -> Dict[str, Optional[float]]:
    """Mede latencia em paralelo por host (ate `samples_per_host` URLs distintas).

    Fail-safe: se TODOS os hosts falharem (ex.: queda de rede no runner), retorna {}
    para evitar descartar todos os canais.
    """
    host_samples: Dict[str, List[str]] = {}
    for ch in channels:
        url = (ch.get("url") or "").strip()
        host = extract_host(url)
        if not host:
            continue
        lst = host_samples.setdefault(host, [])
        if len(lst) < samples_per_host and url not in lst:
            lst.append(url)

    if not host_samples:
        return {}

    def _probe_host(item: Tuple[str, List[str]]) -> Tuple[str, Optional[float]]:
        host, urls = item
        best: Optional[float] = None
        for u in urls:
            ms = probe_single_url(u, timeout=timeout)
            if ms is not None and (best is None or ms < best):
                best = ms
                if best <= 800.0:
                    break
        return host, best

    results: Dict[str, Optional[float]] = {}
    workers = max(1, min(max_workers, len(host_samples)))
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        for host, lat in ex.map(_probe_host, host_samples.items()):
            results[host] = lat

    if not any(v is not None for v in results.values()):
        print(
            "AVISO: todos os hosts falharam no probe — ignorando filtro de latencia.",
            file=sys.stderr,
            flush=True,
        )
        return {}

    return results


def stream_score(ch: dict, latency_ms: Optional[float]) -> Tuple[int, int, int, int, float, str]:
    """Pontua um stream (menor tupla = melhor velocidade e compatibilidade).

    Prioridade: H.264 > H.265/HEVC, HLS (.m3u8) > MPEG-TS (.ts),
    HD > FHD > SD/outro > 4K/UHD, sem tag backup > backup, menor latencia.
    """
    name = ch.get("name") or ""
    url = ch.get("url") or ""

    hevc_penalty = 1 if _HEVC_RE.search(name) else 0
    hls_rank = 0 if is_hls_url(url) else 1

    if _UHD_4K_RE.search(name):
        quality_rank = 3
    elif _FHD_RE.search(name):
        quality_rank = 1
    elif _HD_RE.search(name):
        quality_rank = 0
    else:
        quality_rank = 2

    backup_penalty = 1 if _BACKUP_RE.search(name) else 0
    lat = float(latency_ms) if latency_ms is not None else 9999.0
    return (hevc_penalty, hls_rank, quality_rank, backup_penalty, lat, name.lower())


def deduplicate_and_rank_channels(
    channels: Sequence[dict],
    host_latencies: Dict[str, Optional[float]],
    max_latency_ms: float = MAX_HOST_LATENCY_MS,
    max_alt: int = MAX_ALT_PER_CHANNEL,
) -> Tuple[List[dict], Dict[str, int]]:
    """Remove hosts mortos/lentos, elimina duplicatas por (canal, host) e mantem vias alternativas."""
    dropped_slow_or_dead = 0
    dropped_same_host_dups = 0
    dropped_extra_alts = 0

    best_by_key_host: Dict[Tuple[str, str], Tuple[Tuple, dict]] = {}
    best_logo_by_key: Dict[str, str] = {}

    for ch in channels:
        url = (ch.get("url") or "").strip()
        raw_name = (ch.get("name") or "").strip()
        if not url or not raw_name:
            continue
        host = extract_host(url)
        lat = host_latencies.get(host) if host_latencies else None

        if host_latencies and (lat is None or lat > max_latency_ms):
            dropped_slow_or_dead += 1
            continue

        ch_key = norm(raw_name) or raw_name.lower()
        logo = (ch.get("logo") or "").strip()
        if logo and ch_key not in best_logo_by_key:
            best_logo_by_key[ch_key] = logo

        score = stream_score(ch, lat)
        kh = (ch_key, host)
        prev = best_by_key_host.get(kh)
        if prev is None:
            best_by_key_host[kh] = (score, ch)
        else:
            dropped_same_host_dups += 1
            if score < prev[0]:
                best_by_key_host[kh] = (score, ch)

    # Agrupa vencedores de hosts distintos por canal
    by_key: Dict[str, List[Tuple[float, Tuple, dict, str]]] = {}
    for (ch_key, host), (score, ch) in best_by_key_host.items():
        lat = host_latencies.get(host) if host_latencies else None
        lat_sort = float(lat) if lat is not None else 9999.0
        by_key.setdefault(ch_key, []).append((lat_sort, score, ch, host))

    final_channels: List[dict] = []
    channels_with_alt = 0

    for ch_key, items in by_key.items():
        items.sort(key=lambda t: (t[0], t[1]))
        kept = items[:max(1, max_alt)]
        if len(items) > len(kept):
            dropped_extra_alts += len(items) - len(kept)
        if len(kept) > 1:
            channels_with_alt += 1

        primary_ch = kept[0][2]
        base_name = strip_alt_tag(primary_ch["name"]) or primary_ch["name"]
        primary_group = primary_ch.get("group") or "CANAIS: GERAL"
        fallback_logo = best_logo_by_key.get(ch_key, "")

        for idx, (lat_sort, _score, ch, host) in enumerate(kept, start=1):
            display_name = base_name if idx == 1 else f"{base_name} [Alt {idx}]"
            final_channels.append({
                "name": display_name,
                "epg_lookup_name": base_name,
                "logo": (ch.get("logo") or "").strip() or fallback_logo,
                "group": primary_group,
                "url": ch["url"],
                "host": host,
                "latency_ms": lat_sort if host_latencies else None,
                "alt_index": idx,
                "_ch_key": ch_key,
            })

    final_channels.sort(
        key=lambda c: (
            _group_sort_prio(c["group"]),
            c["group"].lower(),
            c["_ch_key"],
            c["alt_index"],
        )
    )

    stats = {
        "dropped_slow_or_dead_host": dropped_slow_or_dead,
        "dropped_same_host_dups": dropped_same_host_dups,
        "dropped_extra_alts": dropped_extra_alts,
        "channels_with_alt": channels_with_alt,
    }
    return final_channels, stats


def select_fast_channels(
    final_channels: Sequence[dict],
    host_latencies: Dict[str, Optional[float]],
    fast_latency_ms: float = FAST_HOST_LATENCY_MS,
) -> List[dict]:
    """Seleciona subconjunto ultraleve: 1 via por canal, H.264 (sem H.265/4K), host rapido."""
    fast: List[dict] = []
    for ch in final_channels:
        if ch.get("alt_index", 1) != 1:
            continue
        if is_hevc_or_4k(ch.get("name", "")):
            continue
        if host_latencies:
            host = ch.get("host") or extract_host(ch.get("url", ""))
            lat = host_latencies.get(host)
            if lat is None or lat > fast_latency_ms:
                continue
        fast.append(ch)
    return fast


def _has_progs(epg_channels: Dict[str, dict], key: str) -> bool:
    entry = epg_channels.get(key)
    return bool(entry and entry.get("progs"))


def resolve_epg_key(norm_name: str, epg_channels: Dict[str, dict]) -> Optional[str]:
    """Resolve uma chave normalizada de M3U para uma chave com programas no EPG.

    Ordem: (1) exato, (2) ALIASES, (3) sem espacos, (4) ajuste prefixo/sufixo 'tv',
    (5) fallback regional limitado para redes abertas brasileiras.
    """
    if not norm_name:
        return None

    candidates: List[str] = [norm_name]
    if norm_name in ALIASES:
        candidates.extend(ALIASES[norm_name])

    for cand in candidates:
        if _has_progs(epg_channels, cand):
            return cand

    nospace_map: Dict[str, str] = {}
    for k in epg_channels:
        if _has_progs(epg_channels, k):
            ns = k.replace(" ", "")
            nospace_map.setdefault(ns, k)
    for cand in candidates:
        hit = nospace_map.get(cand.replace(" ", ""))
        if hit:
            return hit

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
    _, _, _, subtitle, desc, category = prog
    return (4 if desc else 0) + (2 if subtitle else 0) + (1 if category else 0)


def parse_xmltv_feed(
    xml_bytes: bytes,
    lo: int,
    hi: int,
    store: Optional[Dict[str, dict]] = None,
) -> Tuple[Dict[str, dict], int, int]:
    """Faz parse de um feed XMLTV e mescla em `store` (preservando metadados mais ricos)."""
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


def _format_m3u_lines(
    items: Sequence[dict],
    url_to_cid: Dict[str, str],
    epg_raw_url: str,
) -> Tuple[bytes, int, int]:
    lines: List[str] = [f'#EXTM3U url-tvg="{epg_raw_url}" x-tvg-url="{epg_raw_url}"']
    total = 0
    matched = 0
    for ch in items:
        raw_name = _sanitize_attr(ch.get("name", ""))
        raw_logo = _sanitize_attr(ch.get("logo", ""))
        raw_group = _sanitize_attr(ch.get("group", "CANAIS: GERAL")) or "CANAIS: GERAL"
        url = (ch.get("url") or "").strip()
        if not raw_name or not url:
            continue
        cid = url_to_cid.get(url, "")
        total += 1
        if cid:
            matched += 1
        lines.append(
            f'#EXTINF:-1 tvg-id="{cid}" tvg-name="{raw_name}" '
            f'tvg-logo="{raw_logo}" group-title="{raw_group}",{raw_name}'
        )
        lines.append(url)
    return ("\n".join(lines) + "\n").encode("utf-8"), total, matched


def build_outputs(
    epg_channels: Dict[str, dict],
    channels: Sequence[dict],
    xml_path: str = XML_PATH,
    xml_gz_path: str = XML_GZ_PATH,
    out_m3u_path: str = OUT_M3U_PATH,
    epg_raw_url: str = EPG_RAW_URL,
    out_fast_m3u_path: Optional[str] = OUT_FAST_M3U_PATH,
    fast_channels: Optional[Sequence[dict]] = None,
) -> Dict[str, int]:
    """Alinha Canais.m3u (e Canais_Rapidos.m3u) com o EPG e grava XMLTV valido."""
    active: Dict[str, dict] = {}
    url_to_cid: Dict[str, str] = {}

    for ch in channels:
        raw_name = _sanitize_attr(ch.get("name", ""))
        lookup_name = _sanitize_attr(ch.get("epg_lookup_name") or raw_name)
        raw_logo = _sanitize_attr(ch.get("logo", ""))
        url = (ch.get("url") or "").strip()
        if not raw_name or not url:
            continue

        epg_key = resolve_epg_key(norm(lookup_name), epg_channels)
        if epg_key:
            cid = make_canonical_id(epg_key)
            url_to_cid[url] = cid
            info = active.setdefault(
                cid,
                {
                    "epg_key": epg_key,
                    "display_names": set(),
                    "icon": epg_channels[epg_key].get("icon", ""),
                },
            )
            info["display_names"].add(strip_alt_tag(lookup_name) or lookup_name)
            if not info["icon"] and raw_logo:
                info["icon"] = raw_logo
        else:
            url_to_cid[url] = ""

    if not active:
        return {
            "channels": 0,
            "programmes": 0,
            "with_desc": 0,
            "extinf_total": 0,
            "extinf_matched": 0,
            "fast_total": 0,
            "fast_matched": 0,
            "xml_bytes": 0,
            "gz_bytes": 0,
            "m3u_bytes": 0,
            "fast_bytes": 0,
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

    m3u_bytes, extinf_total, extinf_matched = _format_m3u_lines(
        channels, url_to_cid, epg_raw_url
    )

    _atomic_write_bytes(xml_path, xml_bytes)
    _atomic_write_xml_gz(xml_gz_path, xml_bytes)
    _atomic_write_bytes(out_m3u_path, m3u_bytes)

    fast_total = 0
    fast_matched = 0
    fast_bytes = 0
    if out_fast_m3u_path and fast_channels:
        f_bytes, fast_total, fast_matched = _format_m3u_lines(
            fast_channels, url_to_cid, epg_raw_url
        )
        _atomic_write_bytes(out_fast_m3u_path, f_bytes)
        fast_bytes = os.path.getsize(out_fast_m3u_path)

    return {
        "channels": len(sorted_cids),
        "programmes": prog_total,
        "with_desc": with_desc,
        "extinf_total": extinf_total,
        "extinf_matched": extinf_matched,
        "fast_total": fast_total,
        "fast_matched": fast_matched,
        "xml_bytes": os.path.getsize(xml_path),
        "gz_bytes": os.path.getsize(xml_gz_path),
        "m3u_bytes": os.path.getsize(out_m3u_path),
        "fast_bytes": fast_bytes,
    }


def main(
    feeds: Optional[Sequence[str]] = None,
    extra_m3u_urls: Optional[Sequence[str]] = None,
    skip_latency_probe: Optional[bool] = None,
) -> int:
    dead_urls = load_deadlist(DEADLIST_PATH)
    ext_urls = EXTRA_M3U_URLS if extra_m3u_urls is None else extra_m3u_urls
    raw_channels, meta = collect_br_channels(
        gz_m3u_path=GZ_M3U_PATH,
        data_dir=DATA_DIR,
        dead_urls=dead_urls,
        include_adult=INCLUDE_ADULT,
        extra_m3u_urls=ext_urls,
    )
    if not raw_channels:
        print(
            f"ERRO: nenhum canal BR encontrado em {GZ_M3U_PATH}, {DATA_DIR}/live ou listas externas.",
            file=sys.stderr,
            flush=True,
        )
        return 1

    print(
        f"Canais BR brutos coletados: {len(raw_channels)} ({meta['total_groups']} grupos) | "
        f"Canais.m3u8.gz={meta['from_m3u_gz']} | data/live={meta['from_data_live']} | "
        f"externas={meta['from_external']} | mortos ignorados={meta['dead_skipped']}",
        flush=True,
    )

    do_skip = SKIP_LATENCY_PROBE if skip_latency_probe is None else skip_latency_probe
    host_latencies: Dict[str, Optional[float]] = {}
    if not do_skip:
        host_latencies = probe_hosts_latency(raw_channels)
        if host_latencies:
            alive_hosts = sorted(
                ((lat, h) for h, lat in host_latencies.items() if lat is not None and lat <= MAX_HOST_LATENCY_MS),
                key=lambda x: x[0],
            )
            bad_hosts = sum(
                1 for lat in host_latencies.values() if lat is None or lat > MAX_HOST_LATENCY_MS
            )
            print(
                f"Probe de hosts: {len(alive_hosts)} rapidos/vivos | {bad_hosts} mortos/lentos (>{int(MAX_HOST_LATENCY_MS)} ms)",
                flush=True,
            )
            for lat, h in alive_hosts[:10]:
                print(f"  HOST OK: {h:34} {lat:6.0f} ms", flush=True)

    channels, dedup_stats = deduplicate_and_rank_channels(
        raw_channels,
        host_latencies=host_latencies,
        max_latency_ms=MAX_HOST_LATENCY_MS,
        max_alt=MAX_ALT_PER_CHANNEL,
    )
    if not channels:
        print("ERRO: todos os canais foram filtrados pelo probe/dedup.", file=sys.stderr, flush=True)
        return 1

    fast_channels = select_fast_channels(
        channels,
        host_latencies=host_latencies,
        fast_latency_ms=FAST_HOST_LATENCY_MS,
    )

    print(
        f"Dedup & ranking: {len(channels)} entradas finais ({dedup_stats['channels_with_alt']} canais com [Alt 2]) | "
        f"descartados host morto/lento={dedup_stats['dropped_slow_or_dead_host']} | "
        f"duplicatas mesmo host={dedup_stats['dropped_same_host_dups']} | "
        f"alts extras={dedup_stats['dropped_extra_alts']} | "
        f"Canais_Rapidos={len(fast_channels)}",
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
        out_fast_m3u_path=OUT_FAST_M3U_PATH,
        fast_channels=fast_channels,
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
    pct_fast = (stats["fast_matched"] / stats["fast_total"] * 100.0) if stats["fast_total"] else 0.0
    pct_desc = (stats["with_desc"] / stats["programmes"] * 100.0) if stats["programmes"] else 0.0
    print(
        f"EPG XMLTV gerado: {stats['channels']} canais | "
        f"Canais.m3u: {stats['extinf_matched']}/{stats['extinf_total']} ({pct_m3u:.1f}%) [{stats['m3u_bytes'] // 1024} KB] | "
        f"Canais_Rapidos.m3u: {stats['fast_matched']}/{stats['fast_total']} ({pct_fast:.1f}%) [{stats['fast_bytes'] // 1024} KB] | "
        f"programas: {stats['programmes']} ({pct_desc:.1f}% com sinopse) | "
        f"{XML_PATH}={stats['xml_bytes'] // 1024} KB | {XML_GZ_PATH}={stats['gz_bytes'] // 1024} KB",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
