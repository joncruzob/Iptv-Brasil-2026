#!/usr/bin/env python3
"""Testes unitarios (sem rede) para scripts/gerar_xmltv.py."""
import gzip
import os
import re
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

# Garante import mesmo sob `python3 -I -m unittest scripts/test_gerar_xmltv.py`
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
        self.assertEqual(gx.resolve_epg_key(gx.norm("DISCOVERY TLC FHD H.265"), store), "tlc")
        self.assertEqual(gx.resolve_epg_key(gx.norm("CARTOON NETWOORK FHD H.265"), store), "cartoon network")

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
        m3u_src = "\n".join([
            "#EXTM3U",
            '#EXT-X-SESSION-DATA:DATA-ID="com.xui.1_5_5r2"',
            '#EXTINF:-1 tvg-id="" tvg-name="A&E FHD H.265" tvg-logo="https://example.com/ae-m3u.png" group-title="FILMES",A&E FHD H.265',
            "http://stream.invalid/1.ts",
            '#EXTINF:-1 tvg-id="id.errado.br" tvg-name="GLOBO SP FHD" tvg-logo="https://example.com/globo.png" group-title="ABERTOS",GLOBO SP FHD',
            "http://stream.invalid/2.ts",
            '#EXTINF:-1 tvg-id="sbt.br" tvg-name="SBT NEWS FHD" group-title="NOTICIAS",SBT NEWS FHD',
            "http://stream.invalid/3.ts",
        ]) + "\n"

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

            stats = gx.build_outputs(store, m3u_src, xml_path, gz_path, m3u_path, url)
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

            # Verifica icon do feed e fallback de tvg-logo
            icons = {c.get("id"): (c.find("icon").get("src") if c.find("icon") is not None else "") for c in root.findall("channel")}
            self.assertEqual(icons["a-and-e.br"], "https://example.com/ae.png")
            self.assertEqual(icons["globo.br"], "https://example.com/globo.png")

            with open(m3u_path, encoding="utf-8") as f:
                out_lines = f.read().splitlines()
            self.assertIn(f'url-tvg="{url}"', out_lines[0])
            self.assertIn(f'x-tvg-url="{url}"', out_lines[0])
            self.assertEqual(out_lines[1], '#EXT-X-SESSION-DATA:DATA-ID="com.xui.1_5_5r2"')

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
