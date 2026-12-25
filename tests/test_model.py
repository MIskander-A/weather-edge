import unittest

from weather_edge.brackets import BracketRange
from weather_edge.model import (
    brier_score,
    distribution_from_members,
    evaluate_bracket,
    normalized_prices,
    score_snapshot,
    taker_fee_per_share,
)


class DistributionTests(unittest.TestCase):
    def test_counts_use_half_up_whole_fahrenheit(self):
        brackets = [BracketRange(None, 45), BracketRange(46, 47), BracketRange(48, 49), BracketRange(50, None)]
        values = [10.0, 11.0, 9.0, 9.0]  # 50°F, 51.8→52°F, 48.2→48°F, 48°F
        result = distribution_from_members(values, brackets)
        self.assertEqual(result.counts, [0, 0, 2, 2])
        self.assertEqual(result.probabilities, [0.0, 0.0, 0.5, 0.5])
        self.assertEqual(result.unmapped, 0)
        self.assertAlmostEqual(result.mean_c, 9.75)
        self.assertAlmostEqual(result.std_c, 0.829156, places=5)

    def test_unmapped_members_are_reported(self):
        result = distribution_from_members([10.0, 9.0], [BracketRange(46, 47)])
        self.assertEqual(result.unmapped, 2)
        self.assertEqual(result.counts, [0])


class FeeAndEdgeTests(unittest.TestCase):
    def test_polymarket_weather_fee_formula(self):
        self.assertAlmostEqual(taker_fee_per_share(0.50, 0.01), 0.0025)
        self.assertAlmostEqual(taker_fee_per_share(0.30, 0.01), 0.0021)
        self.assertAlmostEqual(taker_fee_per_share(0.70, 0.01), 0.0021)
        self.assertAlmostEqual(taker_fee_per_share(0.30, 0.05), 0.0105)

    def test_yes_side_net_edge(self):
        result = evaluate_bracket(
            0.50, yes_ask=0.30, no_ask=0.70, fee_rate=0.01, std_c=1.0,
            min_edge=0.15,
        )
        self.assertEqual(result["best_side"], "YES")
        self.assertAlmostEqual(result["yes"]["gross_edge"], 0.20)
        self.assertAlmostEqual(result["yes"]["net_edge"], 0.20 - 0.0021)
        self.assertTrue(result["research_flag"])

    def test_no_side_filter_requires_spread_and_price_range(self):
        base = dict(
            probability_yes=0.50, yes_ask=0.99, no_ask=0.25,
            fee_rate=0.01, min_edge=0.20,
        )
        flagged = evaluate_bracket(**base, std_c=0.9)
        self.assertEqual(flagged["best_side"], "NO")
        self.assertTrue(flagged["research_flag"])
        self.assertFalse(evaluate_bracket(**base, std_c=0.5)["research_flag"])
        out_of_range = evaluate_bracket(
            probability_yes=0.10, yes_ask=0.99, no_ask=0.80,
            fee_rate=0.01, min_edge=0.05, std_c=1.2,
        )
        self.assertEqual(out_of_range["best_side"], "NO")
        self.assertFalse(out_of_range["research_flag"])
        dust = evaluate_bracket(
            probability_yes=0.50, yes_ask=0.30, no_ask=0.70,
            fee_rate=0.01, min_edge=0.15, std_c=1.0, min_top_size=20,
            yes_ask_size=5.0,
        )
        self.assertEqual(dust["best_side"], "YES")
        self.assertFalse(dust["research_flag"])
        liquid = evaluate_bracket(
            probability_yes=0.50, yes_ask=0.30, no_ask=0.70,
            fee_rate=0.01, min_edge=0.15, std_c=1.0, min_top_size=20,
            yes_ask_size=25.0,
        )
        self.assertTrue(liquid["research_flag"])

    def test_unavailable_quotes(self):
        result = evaluate_bracket(0.5, yes_ask=None, no_ask=None, fee_rate=0.01)
        self.assertIsNone(result["best_side"])
        self.assertIsNone(result["best_net_edge"])
        self.assertFalse(result["research_flag"])


class ScoreTests(unittest.TestCase):
    def test_brier_and_normalisation(self):
        self.assertAlmostEqual(brier_score([0.7, 0.3], 0), 0.18)
        self.assertEqual(normalized_prices([0.5, 0.5]), [0.5, 0.5])
        self.assertEqual(normalized_prices([0.7, 0.7]), [0.5, 0.5])
        self.assertIsNone(normalized_prices([0.5, None]))

    def test_score_snapshot(self):
        payload = {
            "brackets": [
                {"market_id": "a", "model_probability": 0.7, "market": {"mid_yes": 0.5}},
                {"market_id": "b", "model_probability": 0.3, "market": {"mid_yes": 0.5}},
            ]
        }
        result = score_snapshot(payload, "a")
        self.assertAlmostEqual(result["model_brier"], 0.18)
        self.assertAlmostEqual(result["market_brier"], 0.5)
        self.assertEqual(result["model_winner_probability"], 0.7)
        self.assertEqual(result["market_winner_probability"], 0.5)
        with self.assertRaises(ValueError):
            score_snapshot(payload, "missing")


if __name__ == "__main__":
    unittest.main()
