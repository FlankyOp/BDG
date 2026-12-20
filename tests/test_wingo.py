import re
import unittest
from pathlib import Path

from wingo import (NUMBER_COLOR_MAP, NUMBER_COLORS, color_matches,
                   get_color, get_colors, get_size, validate_number)
from pattern_detector import ColorMapper, SizeMapper

ROOT = Path(__file__).resolve().parent.parent


class TestWingo(unittest.TestCase):
    def test_colour_map_exact(self):
        self.assertEqual(NUMBER_COLOR_MAP, {
            0: "Red", 1: "Green", 2: "Red", 3: "Green", 4: "Red",
            5: "Green", 6: "Red", 7: "Green", 8: "Red", 9: "Green"})

    def test_js_map_matches_python(self):
        # Parity is enforced against the dashboard's inline COLOR_MAP
        # (the dead assets/js/app.js was deleted).
        js = (ROOT / "bdg_predictor/dashboard.html").read_text()
        block = re.search(r"COLOR_MAP\s*=\s*\{(.*?)\};", js, re.S).group(1)
        parsed = {int(k): v for k, v in
                  re.findall(r"(\d+):\s*'(\w+)'", block)}
        self.assertEqual(parsed, NUMBER_COLOR_MAP)

    def test_dual_colour_semantics(self):
        # 0=Red+Violet, 5=Green+Violet; primary is Red/Green.
        self.assertEqual(get_colors(0), ("Red", "Violet"))
        self.assertEqual(get_colors(5), ("Green", "Violet"))
        self.assertEqual(get_colors(1), ("Green",))
        self.assertEqual(NUMBER_COLORS[5], ("Green", "Violet"))
        self.assertTrue(color_matches("Violet", 0))
        self.assertTrue(color_matches("Violet", 5))
        self.assertTrue(color_matches("Red", 0))
        self.assertFalse(color_matches("Red", 5))
        self.assertTrue(color_matches("Green", 5))
        self.assertFalse(color_matches("Green", 0))

    def test_mappers_agree(self):
        for n in range(10):
            self.assertEqual(ColorMapper.get_color(n), get_color(n))
            self.assertEqual(SizeMapper.get_size(n), get_size(n))
        self.assertEqual([get_size(n) for n in range(10)],
                         ["Small"] * 5 + ["Big"] * 5)

    def test_validate_number_rejects_junk(self):
        for bad in (-1, 10, 3.5, 3.9, 3.0, "3.5", None, True, False, "x"):
            with self.assertRaises(ValueError):
                validate_number(bad)
        self.assertEqual(validate_number("7"), 7)


if __name__ == "__main__":
    unittest.main()
