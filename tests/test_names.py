"""Nicknames: Latin letters and digits, nothing offensive (server/names.py)."""
import json
from pathlib import Path
import unittest

from server.names import NAME_LENGTH, clean_name, offensive

CASES = json.loads((Path(__file__).with_name("name_filter_cases.json")).read_text(encoding="utf-8"))


class NameFilterTests(unittest.TestCase):
    def test_offensive_texts_are_found_in_every_spelling(self):
        # The same cases as tests/name_filter_test.mjs, so the page and the server agree.
        for text in CASES["offensive"]:
            self.assertTrue(offensive(text), text)
        for text in CASES["clean"]:
            self.assertFalse(offensive(text), text)
        self.assertEqual([n for n in range(1000, 10000) if offensive(f"Player{n}")], [])

    def test_nicknames_are_latin_letters_and_digits(self):
        self.assertEqual(NAME_LENGTH, 15)
        for name in CASES["names"]["valid"]:
            self.assertEqual(clean_name(name), name)
        for name in CASES["names"]["invalid"]:
            self.assertIsNone(clean_name(name), name)
        self.assertIsNone(clean_name(None))


if __name__ == "__main__":
    unittest.main()
