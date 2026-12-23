#!/usr/bin/env python3
"""Testes unitarios (sem rede) para scripts/gerar_xmltv.py."""
import gzip
import json
import os
import re
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

# Garante import mesmo sob `python3 -I scripts/test_gerar_xmltv.py`
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import gerar_xmltv as gx  # noqa: E402


def _make_store(keys_with_progs):
    store = {}
    for k in keys_with_progs:
        store[k] = {
            "display_name": k.upper(),
            "icon": "",
            "progs_map": {},
            "progs": [(1700000000, 1700003600, "Programa Teste", "", "Sinopse", "Variedades")],
        }
    return store


class TestGerarXmltv(unittest.TestCase):
    def test_norm_codecs_and_typos(self):
        cases = {
            "A&E FHD H.265": "a and e",
            "TNT NOVELAS 265": "tnt novelas",
            "RECORD SANTA CATARINA HD¹": "record santa catarina",
            "CARTOON NETWOORK FHD H.265": "cartoon network",
            "FOOD NETWOORK": "food network",
            "TOONSCAST": "tooncast",
            "DISCOVERY HOME AND HEALT": "discovery home and health",
            "CANAL BRASIL FHD H.265": "canal brasil",
            "São Paulo/SP  Globo HD": "globo",
            "BR: LIFE TIME": "life time",
            "BR: BABY": "baby",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(gx.norm(raw), expected)

    def test_norm_ignores_alt_tag(self):
        self.assertEqual(gx.norm("AXN [Alt 2]"), "axn")
        self.assertEqual(gx.norm("SPORTV 2 [Alt 2]"), "sportv 2")
        self.assertEqual(gx.norm("A&E HD [Alt 3]"), "a and e")

    def test_regional_and_alias_resolution(self):
        store = _make_store([
            "band",
            "band news",
            "sbt",
            "record",
            "record news",
            "a and e",
            "baby tv",
            "lifetime",
            "tlc",
            "cartoon network",
        ])
        self.assertEqual(gx.resolve_epg_key(gx.norm("BAND SP FHD"), store), "band")
        self.assertEqual(gx.resolve_epg_key(gx.norm("BAND NEWS FHD"), store), "band news")
        self.assertEqual(gx.resolve_epg_key(gx.norm("SBT RJ FHD"), store), "sbt")
        self.assertIsNone(gx.resolve_epg_key(gx.norm("SBT NEWS FHD"), store))
        self.assertEqual(gx.resolve_epg_key(gx.norm("RECORD RJ"), store), "record")
        self.assertEqual(gx.resolve_epg_key(gx.norm("RECORD NEWS"), store), "record news")
        self.assertIsNone(gx.resolve_epg_key(gx.norm("EVANGELIZAR HD"), store))
        self.assertEqual(gx.resolve_epg_key(gx.norm("BR: LIFE TIME"), store), "lifetime")
        self.assertEqual(gx.resolve_epg_key(gx.norm("BR: BABY"), store), "baby tv")
        self.assertEqual(gx.resolve_epg_key(gx.norm("DISCOVERY TLC FHD H.265"), store), "tlc")
        self.assertEqual(gx.resolve_epg_key(gx.norm("CARTOON NETWOORK FHD H.265"), store), "cartoon network")

    def test_external_m3u_stream_filter(self):
        lines = [
            "\ufeff#EXTM3U",
            '#EXTINF:-1 group-title="CANAIS: MAX - CHAMPIONS LEAGUE ⚽",MAX 1',
            "http://ok.invalid/max1.ts",
            '#EXTINF:-1 group-title="CANAIS: FILMES E SÉRIES ✨",A&E HD',
            "http://ok.invalid/ae.ts",
            '#EXTINF:-1 group-title="JOGOS DE HOJE ⚽",JOGOS DE HOJE',
            "http://ok.invalid/jogos.ts",
            '#EXTINF:-1 group-title="NOVELAS ❤️",Novela Ep 1',
            "http://vod.invalid/novela.ts",
            '#EXTINF:-1 group-title="Series | Netflix",Serie S01E01',
            "http://vod.invalid/series/foo/1.mp4",
            '#EXTINF:-1 group-title="RÁDIOS FM ✨",RADIO POP',
            "http://radio.invalid/pop.ts",
            '#EXTINF:-1 group-title="Z - CANAIS: ADULTOS ⛔",ADULTO 1',
            "http://adult.invalid/1.ts",
            '#EXTINF:-1 group-title="CANAIS: ESPORTES",PT: EUROSPORT 1',
            "http://pt.invalid/eu1.ts",
            '#EXTINF:-1 group-title="CANAIS: ESPORTES",US: ESPN USA',
            "http://us.invalid/espn.ts",
            '#EXTINF:-1 group-title="Canais | Variedades",Filme VOD',
            "http://vod.invalid/movie/123.ts",
        ]
        seen = set()
        items, _ = gx.parse_m3u_stream(lines, dead_urls=set(), seen_urls=seen, filter_group=True)
        urls = [c["url"] for c in items]
        self.assertEqual(urls, [
            "http://ok.invalid/max1.ts",
            "http://ok.invalid/ae.ts",
            "http://ok.invalid/jogos.ts",
        ])

    def test_dedup_no_same_host_duplicates_and_prefers_hls_h264_hd(self):
        channels = [
            {"name": "A&E 4K", "logo": "", "group": "CANAIS: FILMES", "url": "http://host-ts.org:80/4k.ts"},
            {"name": "A&E FHD H.265", "logo": "", "group": "CANAIS: FILMES", "url": "http://host-ts.org:80/hevc.ts"},
            {"name": "A&E FHD", "logo": "", "group": "CANAIS: FILMES", "url": "http://host-ts.org:80/fhd.ts"},
            {"name": "A&E HD", "logo": "https://img/ae.png", "group": "CANAIS: FILMES", "url": "http://host-ts.org:80/hd.ts"},
            {"name": "A&E HD ²", "logo": "", "group": "CANAIS: FILMES", "url": "http://host-ts.org:80/hd2.ts"},
            {"name": "A&E HD", "logo": "", "group": "LAME | BRAZIL VIP", "url": "https://host-hls.com/ae.m3u8"},
            {"name": "A&E HD", "logo": "", "group": "CANAIS: FILMES", "url": "http://host-dead.invalid/ae.ts"},
            {"name": "A&E HD", "logo": "", "group": "CANAIS: FILMES", "url": "http://host-slow.invalid/ae.ts"},
        ]
        latencies = {
            "host-ts.org:80": 1200.0,
            "host-hls.com": 350.0,
            "host-dead.invalid": None,
            "host-slow.invalid": 5000.0,
        }
        final, stats = gx.deduplicate_and_rank_channels(channels, latencies, max_latency_ms=3500.0, max_alt=2)
        self.assertEqual(len(final), 2)
        self.assertEqual(stats["dropped_slow_or_dead_host"], 2)
        self.assertEqual(stats["dropped_same_host_dups"], 4)
        self.assertEqual(stats["channels_with_alt"], 1)

        # 1a via: host HLS mais rapido
        self.assertEqual(final[0]["url"], "https://host-hls.com/ae.m3u8")
        self.assertEqual(final[0]["alt_index"], 1)
        self.assertEqual(final[0]["logo"], "https://img/ae.png")  # herdado
        # 2a via: melhor stream H.264 HD do host TS (nao 4K, nao H.265, nao HD ²)
        self.assertEqual(final[1]["url"], "http://host-ts.org:80/hd.ts")
        self.assertEqual(final[1]["alt_index"], 2)
        self.assertEqual(final[1]["name"], "A&E HD [Alt 2]")
        self.assertEqual(final[1]["epg_lookup_name"], "A&E HD")
        self.assertEqual(final[1]["group"], final[0]["group"])

        # Zero (ch_key, host) duplicados
        pairs = [(c["_ch_key"], c["host"]) for c in final]
        self.assertEqual(len(pairs), len(set(pairs)))

    def test_select_fast_channels_excludes_hevc_4k_and_slow(self):
        channels = [
            {"name": "A&E HD", "url": "https://fast.com/ae.m3u8", "host": "fast.com", "alt_index": 1},
            {"name": "A&E HD [Alt 2]", "url": "http://mid.com/ae.ts", "host": "mid.com", "alt_index": 2},
            {"name": "HBO FHD H.265", "url": "https://fast.com/hbo.m3u8", "host": "fast.com", "alt_index": 1},
            {"name": "SPORTV 4K", "url": "https://fast.com/sp.m3u8", "host": "fast.com", "alt_index": 1},
            {"name": "ESPN HD", "url": "http://mid.com/espn.ts", "host": "mid.com", "alt_index": 1},
        ]
        lat = {"fast.com": 400.0, "mid.com": 2600.0}
        fast = gx.select_fast_channels(channels, lat, fast_latency_ms=2000.0)
        self.assertEqual([c["name"] for c in fast], ["A&E HD"])

    def test_collect_br_channels_filters_dead_vod_and_foreign(self):
        with tempfile.TemporaryDirectory() as tmp:
            gz_m3u = os.path.join(tmp, "Canais.m3u8.gz")
            dead_path = os.path.join(tmp, "deadlist.json")
            data_dir = os.path.join(tmp, "data")
            live_dir = os.path.join(data_dir, "live")
            os.makedirs(live_dir)

            with gzip.open(gz_m3u, "wt", encoding="utf-8") as f:
                f.write("\n".join([
                    "#EXTM3U",
                    '#EXTINF:-1 tvg-name="A&E FHD" tvg-logo="https://ex/ae.png" group-title="CANAIS: FILMES E SÉRIES ✨",A&E FHD',
                    "http://alive.invalid/ae.ts",
                    '#EXTINF:-1 tvg-name="MORTO HD" group-title="CANAIS: FILMES E SÉRIES ✨",MORTO HD',
                    "http://dead.invalid/1.ts",
                ]) + "\n")

            with open(dead_path, "w", encoding="utf-8") as f:
                json.dump({"dead": ["http://dead.invalid/1.ts", "http://dead.invalid/2.ts"]}, f)

            catalog = {
                "live": [
                    {"slug": "canais-hbo", "label": "CANAIS: HBO ✨", "count": 3},
                    {"slug": "abertos-variados", "label": "Abertos · Variados", "count": 1},
                    {"slug": "lame-brazil-vip", "label": "LAME | BRAZIL VIP", "count": 1},
                    {"slug": "malhacao", "label": "MALHAÇÃO ❤️", "count": 1},
                    {"slug": "radios-fm", "label": "RÁDIOS FM ✨", "count": 1},
                    {"slug": "z-canais-adultos", "label": "Z - CANAIS: ADULTOS ⛔", "count": 1},
                    {"slug": "usa-vip", "label": "USA VIP", "count": 1},
                ]
            }
            with open(os.path.join(data_dir, "catalog.json"), "w", encoding="utf-8") as f:
                json.dump(catalog, f)

            files = {
                "canais-hbo.json": [
                    {"t": "HBO FHD", "l": "https://ex/hbo.png", "u": "http://alive.invalid/hbo.ts"},
                    {"t": "A&E DUP", "l": "", "u": "http://alive.invalid/ae.ts"},
                    {"t": "HBO MORTO", "l": "", "u": "http://dead.invalid/2.ts"},
                    {"t": "SERIE VOD", "l": "", "u": "http://alive.invalid/series/foo/1.mp4"},
                ],
                "abertos-variados.json": [
                    {"t": "TV Local", "l": "", "u": "https://alive.invalid/local.m3u8"},
                ],
                "lame-brazil-vip.json": [
                    {"t": "BR: BABY", "l": "", "u": "http://alive.invalid/baby.ts"},
                ],
                "malhacao.json": [{"t": "Malhacao S01E01", "l": "", "u": "http://alive.invalid/m.mp4"}],
                "radios-fm.json": [{"t": "RADIO POP", "l": "", "u": "http://alive.invalid/r.ts"}],
                "z-canais-adultos.json": [{"t": "ADULT 1", "l": "", "u": "http://alive.invalid/a.ts"}],
                "usa-vip.json": [{"t": "USA: CNN", "l": "", "u": "http://alive.invalid/u.ts"}],
            }
            for fname, content in files.items():
                with open(os.path.join(live_dir, fname), "w", encoding="utf-8") as f:
                    json.dump(content, f)

            dead = gx.load_deadlist(dead_path)
            channels, meta = gx.collect_br_channels(gz_m3u, data_dir, dead, include_adult=False)
            urls = [c["url"] for c in channels]
            groups = {c["group"] for c in channels}

            self.assertEqual(len(channels), 4)
            self.assertEqual(meta["from_m3u_gz"], 1)
            self.assertEqual(meta["from_data_live"], 3)
            self.assertEqual(meta["dead_skipped"], 2)
            self.assertIn("http://alive.invalid/ae.ts", urls)
            self.assertIn("http://alive.invalid/hbo.ts", urls)
            self.assertIn("https://alive.invalid/local.m3u8", urls)
            self.assertIn("http://alive.invalid/baby.ts", urls)
            self.assertNotIn("USA VIP", groups)
            self.assertNotIn("MALHAÇÃO ❤️", groups)
            self.assertNotIn("RÁDIOS FM ✨", groups)
            self.assertNotIn("Z - CANAIS: ADULTOS ⛔", groups)
            self.assertIn("CANAIS: FILMES E SÉRIES ✨", groups)

    def test_build_outputs_writes_both_m3us_aligned(self):
        xml_feed = b"""<?xml version="1.0" encoding="utf-8"?>
<tv>
  <channel id="SP.A&amp;E.br">
    <display-name>S\xc3\xa3o Paulo/SP  A&amp;E HD</display-name>
    <icon src="https://example.com/ae.png"/>
  </channel>
  <channel id="SP.Globo.br">
    <display-name>S\xc3\xa3o Paulo/SP  Globo HD</display-name>
  </channel>
  <programme start="20261222180000 +0000" stop="20261222190000 +0000" channel="SP.A&amp;E.br">
    <title>Show AE</title>
    <sub-title>Ep 1</sub-title>
    <desc>Descricao completa do programa.</desc>
    <category>Series</category>
  </programme>
  <programme start="20261222180000 +0000" stop="20261222190000 +0000" channel="SP.Globo.br">
    <title>Jornal Nacional</title>
    <desc>Noticias do dia.</desc>
  </programme>
</tv>
"""
        channels = [
            {"name": "A&E HD", "epg_lookup_name": "A&E HD", "logo": "", "group": "CANAIS: FILMES", "url": "https://fast/ae.m3u8", "alt_index": 1},
            {"name": "A&E HD [Alt 2]", "epg_lookup_name": "A&E HD", "logo": "", "group": "CANAIS: FILMES", "url": "http://alt/ae.ts", "alt_index": 2},
            {"name": "GLOBO SP FHD", "epg_lookup_name": "GLOBO SP FHD", "logo": "https://example.com/globo.png", "group": "CANAIS: ABERTOS", "url": "http://stream/2.ts", "alt_index": 1},
            {"name": "SBT NEWS FHD", "epg_lookup_name": "SBT NEWS FHD", "logo": "", "group": "CANAIS: NOTICIAS", "url": "http://stream/3.ts", "alt_index": 1},
        ]
        fast_channels = [channels[0], channels[2]]

        lo = gx.parse_xmltv_time("20261222170000 +0000")
        hi = gx.parse_xmltv_time("20261223170000 +0000")
        store, n_ch, n_pr = gx.parse_xmltv_feed(xml_feed, lo, hi)
        self.assertEqual(n_ch, 2)
        self.assertEqual(n_pr, 2)

        with tempfile.TemporaryDirectory() as tmp:
            xml_path = os.path.join(tmp, "epg.xml")
            gz_path = os.path.join(tmp, "epg.xml.gz")
            m3u_path = os.path.join(tmp, "Canais.m3u")
            fast_path = os.path.join(tmp, "Canais_Rapidos.m3u")
            url = "https://raw.githubusercontent.com/joncruzob/Iptv-Brasil-2026/main/epg.xml.gz"

            stats = gx.build_outputs(
                store, channels, xml_path, gz_path, m3u_path, url,
                out_fast_m3u_path=fast_path, fast_channels=fast_channels,
            )
            self.assertEqual(stats["channels"], 2)
            self.assertEqual(stats["extinf_total"], 4)
            self.assertEqual(stats["extinf_matched"], 3)
            self.assertEqual(stats["fast_total"], 2)
            self.assertEqual(stats["fast_matched"], 2)

            with open(xml_path, "rb") as f:
                raw_xml = f.read()
            with gzip.open(gz_path, "rb") as f:
                self.assertEqual(f.read(), raw_xml)

            root = ET.fromstring(raw_xml)
            tags = [el.tag for el in root]
            first_prog = tags.index("programme")
            self.assertEqual(sum(1 for t in tags[first_prog:] if t == "channel"), 0)
            ch_ids = {c.get("id") for c in root.findall("channel")}

            with open(m3u_path, encoding="utf-8") as f:
                extinfs = [l for l in f.read().splitlines() if l.startswith("#EXTINF")]
            tids = [re.search(r'tvg-id="([^"]*)"', l).group(1) for l in extinfs]
            self.assertEqual(tids, ["a-and-e.br", "a-and-e.br", "globo.br", ""])

            with open(fast_path, encoding="utf-8") as f:
                fast_lines = f.read().splitlines()
            self.assertIn(f'url-tvg="{url}"', fast_lines[0])
            fast_extinfs = [l for l in fast_lines if l.startswith("#EXTINF")]
            for l in fast_extinfs:
                self.assertIn(re.search(r'tvg-id="([^"]*)"', l).group(1), ch_ids)

    def test_failsafe_preserves_existing_epg(self):
        with tempfile.TemporaryDirectory() as tmp:
            gz_m3u = os.path.join(tmp, "Canais.m3u8.gz")
            data_dir = os.path.join(tmp, "data")
            dead_path = os.path.join(tmp, "deadlist.json")
            out_m3u = os.path.join(tmp, "Canais.m3u")
            out_fast = os.path.join(tmp, "Canais_Rapidos.m3u")
            xml_path = os.path.join(tmp, "epg.xml")
            gz_path = os.path.join(tmp, "epg.xml.gz")

            with gzip.open(gz_m3u, "wt", encoding="utf-8") as f:
                f.write('#EXTM3U\n#EXTINF:-1 tvg-id="" tvg-name="A&E",A&E\nhttp://x/1.ts\n')

            sentinel_xml = b"<tv><channel id='keep'><display-name>Keep</display-name></channel></tv>"
            sentinel_gz = gzip.compress(sentinel_xml)
            with open(xml_path, "wb") as f:
                f.write(sentinel_xml)
            with open(gz_path, "wb") as f:
                f.write(sentinel_gz)

            with (
                patch.object(gx, "GZ_M3U_PATH", gz_m3u),
                patch.object(gx, "DATA_DIR", data_dir),
                patch.object(gx, "DEADLIST_PATH", dead_path),
                patch.object(gx, "OUT_M3U_PATH", out_m3u),
                patch.object(gx, "OUT_FAST_M3U_PATH", out_fast),
                patch.object(gx, "XML_PATH", xml_path),
                patch.object(gx, "XML_GZ_PATH", gz_path),
                patch.object(gx, "fetch_feed", side_effect=RuntimeError("network down")),
            ):
                rc = gx.main(
                    feeds=["https://example.invalid/feed.xml.gz"],
                    extra_m3u_urls=[],
                    skip_latency_probe=True,
                )

            self.assertEqual(rc, 0)
            with open(xml_path, "rb") as f:
                self.assertEqual(f.read(), sentinel_xml)
            with open(gz_path, "rb") as f:
                self.assertEqual(f.read(), sentinel_gz)
            self.assertFalse(os.path.exists(out_m3u))
            self.assertFalse(os.path.exists(out_fast))


if __name__ == "__main__":
    unittest.main()
