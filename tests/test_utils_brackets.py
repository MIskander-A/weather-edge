import unittest

from weather_edge.brackets import (
    BracketParseError,
    BracketRange,
    find_bracket_index,
    parse_bracket_range,
    validate_partition,
)
from weather_edge.utils import c_to_f_rounded


class TemperatureConversionTests(unittest.TestCase):
    def test_polymarket_rule_examples(self):
        # Examples copied from the live NYC market description (2026-12-25).
        self.assertEqual(c_to_f_rounded(18.3), 65)   # 64.94°F
        self.assertEqual(c_to_f_rounded(17.8), 64)   # 64.04°F
        self.assertEqual(c_to_f_rounded(19.0), 66)   # 66.2°F
        self.assertEqual(c_to_f_rounded(-22.5), -8)  # -8.5°F, ties round UP

    def test_common_values(self):
        self.assertEqual(c_to_f_rounded(0), 32)
        self.assertEqual(c_to_f_rounded(11.7), 53)
        self.assertEqual(c_to_f_rounded(-40), -40)
        self.assertEqual(c_to_f_rounded(37.0), 99)   # 98.6 -> 99


class BracketParsingTests(unittest.TestCase):
    def test_three_label_shapes(self):
        self.assertEqual(parse_bracket_range("45°F or below"), BracketRange(None, 45))
        self.assertEqual(parse_bracket_range("52°F to 53°F"), BracketRange(52, 53))
        self.assertEqual(parse_bracket_range("64°F or higher"), BracketRange(64, None))

    def test_question_fallback(self):
        self.assertEqual(
            parse_bracket_range("between 46°F and 47°F"), BracketRange(46, 47)
        )
        self.assertEqual(parse_bracket_range("42°F or lower"), BracketRange(None, 42))

    def test_negative_values(self):
        self.assertEqual(parse_bracket_range("-5°F or below"), BracketRange(None, -5))
        self.assertEqual(parse_bracket_range("-3°F to -2°F"), BracketRange(-3, -2))

    def test_invalid_label_raises(self):
        with self.assertRaises(BracketParseError):
            parse_bracket_range("Tomorrow will be nice")
        with self.assertRaises(BracketParseError):
            parse_bracket_range("50°F to 49°F")

    def test_find_bracket(self):
        brackets = [BracketRange(None, 45), BracketRange(46, 47), BracketRange(48, None)]
        self.assertEqual(find_bracket_index(brackets, 45), 0)
        self.assertEqual(find_bracket_index(brackets, 46), 1)
        self.assertEqual(find_bracket_index(brackets, 47), 1)
        self.assertEqual(find_bracket_index(brackets, 48), 2)
        self.assertIsNone(find_bracket_index([BracketRange(46, 47)], 48))

    def test_partition_validation(self):
        validate_partition(
            [BracketRange(None, 45), BracketRange(46, 47), BracketRange(48, None)]
        )
        with self.assertRaises(ValueError):
            validate_partition([BracketRange(45, 46), BracketRange(48, None)])
        with self.assertRaises(ValueError):
            validate_partition([BracketRange(None, 45), BracketRange(47, None)])
        with self.assertRaises(ValueError):
            validate_partition(
                [
                    BracketRange(None, 45),
                    BracketRange(46, 47),
                    BracketRange(47, 48),
                    BracketRange(49, None),
                ]
            )


if __name__ == "__main__":
    unittest.main()
