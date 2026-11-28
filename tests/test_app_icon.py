"""The app icon: one mark, three encodings, linked from the head (prd/83 follow-up).

A favicon is easy to lose: nothing in the test suite notices a missing file, and a
browser silently falls back to requesting ``/favicon.ico`` (the 404 that used to
appear in the access log on every page load). These are shape checks, not art
criticism: the files exist, the SVG is well-formed and scalable, the PNGs have the
pixel size their ``sizes`` attribute claims, and the head links them.
"""

from __future__ import annotations

import re
import struct
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"


def png_size(path: Path) -> tuple[int, int]:
    head = path.read_bytes()[:24]
    assert head[:8] == b"\x89PNG\r\n\x1a\n", f"{path.name} is not a PNG"
    width, height = struct.unpack(">II", head[16:24])
    return width, height


class AppIconTests(unittest.TestCase):
    def test_the_svg_is_a_scalable_mark(self):
        svg = APP / "favicon.svg"
        self.assertTrue(svg.exists(), "app/favicon.svg is missing")
        text = svg.read_text(encoding="utf-8")
        root = ET.fromstring(text)
        self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertEqual(root.get("viewBox"), "0 0 64 64")
        self.assertIn("<title>megaspeed</title>", text, "an icon needs its name")
        # the mark is two chevrons on the app palette, not an imported bitmap
        self.assertEqual(text.count("<path"), 2)
        self.assertIn("#63B1FF", text)
        self.assertIn("#151924", (APP / "style.css").read_text(encoding="utf-8"),
                      "theme-color should be an existing app token value")

    def test_the_raster_fallbacks_are_the_size_they_claim(self):
        self.assertEqual(png_size(APP / "favicon-32.png"), (32, 32))
        self.assertEqual(png_size(APP / "apple-touch-icon.png"), (180, 180))

    def test_the_head_links_the_icon_and_the_browser_theme(self):
        head = (APP / "index.html").read_text(encoding="utf-8")
        self.assertRegex(head, r'<link rel="icon" href="/favicon\.svg" type="image/svg\+xml">')
        self.assertRegex(head, r'<link rel="icon" href="/favicon-32\.png" sizes="32x32"')
        self.assertRegex(head, r'<link rel="apple-touch-icon" href="/apple-touch-icon\.png">')
        self.assertRegex(head, r'<meta name="theme-color" content="#151924">')
        # one icon link set, not several generations of it
        self.assertEqual(len(re.findall(r'rel="icon"', head)), 2)
        self.assertEqual(len(re.findall(r'rel="apple-touch-icon"', head)), 1)


if __name__ == "__main__":
    unittest.main()
