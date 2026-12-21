"""Pricing policy parity and offline public API regression tests."""
import importlib.util
import unittest
from pathlib import Path
from api_providers import pricing

ROOT = Path(__file__).resolve().parents[1]


class PricingTests(unittest.TestCase):
    def test_vendored_copy_matches_package(self):
        self.assertEqual((ROOT / "cli/pricing.py").read_bytes(),
                         (ROOT / "src/api_providers/pricing.py").read_bytes())

    def test_catalog_tier_and_estimate(self):
        catalog = [{"id": "test/model", "pricing": {"prompt": "0.000001",
                    "completion": "0.000002", "overrides": [
                    {"min_prompt_tokens": 100, "prompt": "0.000003"}]}}]
        self.assertEqual(pricing.price_for("OpenRouter", "", "test/model", 100, catalog)[:2], (3, 2))
        cost, tin, basis = pricing.estimate_cost("OpenRouter", "", "test/model",
                                                [{"content": "abc"}], 100, catalog)
        self.assertAlmostEqual(cost, (tin + 200) / 1e6)
        self.assertIn("live", basis)

    def test_missing_usage_and_reported_cost(self):
        self.assertEqual(pricing.calculate_cost("OpenAI", "", "unknown", {"prompt_tokens": 10}), (None, "none"))
        self.assertEqual(pricing.calculate_cost("OpenAI", "", "unknown", {"cost": 0.02}), (0.02, "reported"))
        self.assertEqual(pricing.calculate_cost("Ollama", "http://localhost:11434", "unknown", {}), (0.0, "free endpoint"))
        self.assertAlmostEqual(pricing.calculate_cost("OpenAI", "", "unknown",
                               {"input_tokens": 100, "output_tokens": 100})[0], 0.021)

    def test_unknown_model_and_local_policy(self):
        self.assertEqual(pricing.price_for("Custom", "http://localhost:8080", "unknown")[:2], (30, 180))
        self.assertEqual(pricing.price_for("Ollama", "http://localhost:11434", "unknown")[:2], (0, 0))
