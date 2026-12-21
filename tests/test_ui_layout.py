"""Layout regression tests that do not require Pygame or a display."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ui_layout import control_positions, wrap_text


class LayoutTests(unittest.TestCase):
    def test_existing_positions_preserved_when_labels_fit(self):
        self.assertEqual(control_positions([15, 110, 220], [60, 75, 80], 630), [15, 110, 220])

    def test_longer_labels_push_following_controls(self):
        self.assertEqual(control_positions([10, 78, 150], [68, 82, 75], 630), [10, 84, 172])

    def test_controls_pack_when_preferred_positions_exceed_boundary(self):
        positions = control_positions([15, 200, 540], [100, 120, 110], 630)
        self.assertEqual(positions, [10, 116, 242])

    def test_no_fit(self):
        self.assertIsNone(control_positions([10, 200], [400, 400], 630))

    def test_wrap_words(self):
        self.assertEqual(wrap_text("one two three", 7, len), ["one two", "three"])

    def test_wrap_long_word(self):
        self.assertEqual(wrap_text("a verylongword", 5, len), ["a", "veryl", "ongwo", "rd"])

    def test_truncate_with_ellipsis(self):
        lines = wrap_text("abcdef ghijkl", 5, len, 2)
        self.assertEqual(lines, ["abcde", "f…"])
        self.assertTrue(all(len(line) <= 5 for line in lines))


if __name__ == "__main__":
    unittest.main()
