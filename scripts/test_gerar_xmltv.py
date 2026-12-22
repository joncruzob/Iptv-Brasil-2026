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
                    {"t": "A&E DUP", "l": "", "u": "http://alive.invalid/ae.ts"},  # duplicata URL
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
            self.assertNotIn("http://dead.invalid/1.ts", urls)
            self.assertNotIn("http://dead.invalid/2.ts", urls)
            self.assertNotIn("http://alive.invalid/series/foo/1.mp4", urls)
            self.assertNotIn("USA VIP", groups)
            self.assertNotIn("MALHAÇÃO ❤️", groups)
            self.assertNotIn("RÁDIOS FM ✨", groups)
            self.assertNotIn("Z - CANAIS: ADULTOS ⛔", groups)
            self.assertIn("CANAIS: FILMES E SÉRIES ✨", groups)

    def test_xmltv_order_sinopse_and_m3u_alignment(self):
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
            {"name": "A&E FHD H.265", "logo": "https://example.com/ae-m3u.png", "group": "CANAIS: FILMES", "url": "http://stream.invalid/1.ts"},
            {"name": "GLOBO SP FHD", "logo": "https://example.com/globo.png", "group": "CANAIS: ABERTOS", "url": "http://stream.invalid/2.ts"},
            {"name": "SBT NEWS FHD", "logo": "", "group": "CANAIS: NOTICIAS", "url": "http://stream.invalid/3.ts"},
        ]

        lo = gx.parse_xmltv_time("20261222170000 +0000")
        hi = gx.parse_xmltv_time("20261223170000 +0000")
        store, n_ch, n_pr = gx.parse_xmltv_feed(xml_feed, lo, hi)
        self.assertEqual(n_ch, 2)
        self.assertEqual(n_pr, 2)

        with tempfile.TemporaryDirectory() as tmp:
            xml_path = os.path.join(tmp, "epg.xml")
            gz_path = os.path.join(tmp, "epg.xml.gz")
            m3u_path = os.path.join(tmp, "Canais.m3u")
            url = "https://raw.githubusercontent.com/joncruzob/Iptv-Brasil-2026/main/epg.xml.gz"

            stats = gx.build_outputs(store, channels, xml_path, gz_path, m3u_path, url)
            self.assertEqual(stats["channels"], 2)
            self.assertEqual(stats["programmes"], 2)
            self.assertEqual(stats["with_desc"], 2)
            self.assertEqual(stats["extinf_total"], 3)
            self.assertEqual(stats["extinf_matched"], 2)

            with open(xml_path, "rb") as f:
                raw_xml = f.read()
            with gzip.open(gz_path, "rb") as f:
                self.assertEqual(f.read(), raw_xml)

            root = ET.fromstring(raw_xml)
            tags = [el.tag for el in root]
            first_prog = tags.index("programme")
            self.assertEqual(sum(1 for t in tags[first_prog:] if t == "channel"), 0)

            ch_ids = {c.get("id") for c in root.findall("channel")}
            for p in root.findall("programme"):
                self.assertIn(p.get("channel"), ch_ids)
                desc_el = p.find("desc")
                self.assertIsNotNone(desc_el)
                self.assertEqual(desc_el.get("lang"), "pt")

            icons = {
                c.get("id"): (c.find("icon").get("src") if c.find("icon") is not None else "")
                for c in root.findall("channel")
            }
            self.assertEqual(icons["a-and-e.br"], "https://example.com/ae.png")
            self.assertEqual(icons["globo.br"], "https://example.com/globo.png")

            with open(m3u_path, encoding="utf-8") as f:
                out_lines = f.read().splitlines()
            self.assertIn(f'url-tvg="{url}"', out_lines[0])
            self.assertIn(f'x-tvg-url="{url}"', out_lines[0])

            extinfs = [l for l in out_lines if l.startswith("#EXTINF")]
            tid_0 = re.search(r'tvg-id="([^"]*)"', extinfs[0]).group(1)
            tid_1 = re.search(r'tvg-id="([^"]*)"', extinfs[1]).group(1)
            tid_2 = re.search(r'tvg-id="([^"]*)"', extinfs[2]).group(1)
            self.assertEqual(tid_0, "a-and-e.br")
            self.assertEqual(tid_1, "globo.br")
            self.assertEqual(tid_2, "")
            self.assertIn(tid_0, ch_ids)
            self.assertIn(tid_1, ch_ids)

    def test_failsafe_preserves_existing_epg(self):
        with tempfile.TemporaryDirectory() as tmp:
            gz_m3u = os.path.join(tmp, "Canais.m3u8.gz")
            data_dir = os.path.join(tmp, "data")
            dead_path = os.path.join(tmp, "deadlist.json")
            out_m3u = os.path.join(tmp, "Canais.m3u")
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
                patch.object(gx, "XML_PATH", xml_path),
                patch.object(gx, "XML_GZ_PATH", gz_path),
                patch.object(gx, "fetch_feed", side_effect=RuntimeError("network down")),
            ):
                rc = gx.main(feeds=["https://example.invalid/feed.xml.gz"])

            self.assertEqual(rc, 0)
            with open(xml_path, "rb") as f:
                self.assertEqual(f.read(), sentinel_xml)
            with open(gz_path, "rb") as f:
                self.assertEqual(f.read(), sentinel_gz)
            self.assertFalse(os.path.exists(out_m3u))


if __name__ == "__main__":
    unittest.main()
