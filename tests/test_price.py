"""Tests for the M2 pricing layer.

The properties that matter: a stored cost never changes on its own, an unknown
model produces NULL rather than a plausible-looking zero, and the published
cache multipliers are applied to the right token buckets.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.price import (  # noqa: E402
    PriceError, Prices, compute_cost, load_prices, semantic_hash)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Row(dict):
    """Stands in for a sqlite3.Row or a UsageRecord."""


def row(**kw):
    base = dict(input_tokens=0, output_tokens=0, thinking_tokens=0,
                cache_read_tokens=0, cache_write_5m_tokens=0,
                cache_write_1h_tokens=0, web_search_requests=0,
                web_fetch_requests=0)
    base.update(kw)
    return Row(base)


def write_prices(models: dict, tools: dict | None = None, rev: int = 1,
                 meta: dict | None = None) -> str:
    d = tempfile.mkdtemp()
    payload = {"rev": rev, "models": models,
               "server_tools": tools or {"web_search_per_request": 0.01}}
    if meta is not None:
        payload["meta"] = meta
    with open(f"{d}/prices.json", "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    return d


SIMPLE = {
    "m1": [{"effective_from": "2000-01-01", "input": 10.0, "output": 100.0,
            "cache_write_5m": 12.5, "cache_write_1h": 20.0, "cache_read": 1.0}]
}


class ResolveTests(unittest.TestCase):
    def test_rate_lookup(self):
        p = load_prices(write_prices(SIMPLE))
        r = p.resolve("m1", "2026-06-01")
        self.assertEqual((r.input, r.output, r.cache_read), (10.0, 100.0, 1.0))

    def test_unknown_model_returns_none_not_zero(self):
        """An unpriced row must be visibly NULL, never a plausible $0.00."""
        p = load_prices(write_prices(SIMPLE))
        self.assertIsNone(p.resolve("no-such-model", "2026-06-01"))

    def test_dated_snapshot_id_falls_back_to_base_id(self):
        """Real ids carry date suffixes: claude-haiku-4-5-20251001."""
        p = load_prices(write_prices({"claude-haiku-4-5": SIMPLE["m1"]}))
        self.assertIsNotNone(p.resolve("claude-haiku-4-5-20251001", "2026-06-01"))

    def test_latest_entry_at_or_before_the_date_wins(self):
        models = {"m1": [
            {"effective_from": "2000-01-01", "input": 10.0, "output": 100.0,
             "cache_write_5m": 12.5, "cache_write_1h": 20.0, "cache_read": 1.0},
            {"effective_from": "2026-07-01", "input": 8.0, "output": 80.0,
             "cache_write_5m": 10.0, "cache_write_1h": 16.0, "cache_read": 0.8},
        ]}
        p = load_prices(write_prices(models))
        self.assertEqual(p.resolve("m1", "2026-06-30").output, 100.0)
        self.assertEqual(p.resolve("m1", "2026-07-01").output, 80.0)
        self.assertEqual(p.resolve("m1", "2026-12-31").output, 80.0)

    def test_date_before_every_entry_is_unpriced(self):
        models = {"m1": [{"effective_from": "2026-07-01", "input": 1.0, "output": 1.0,
                          "cache_write_5m": 1.0, "cache_write_1h": 1.0, "cache_read": 1.0}]}
        p = load_prices(write_prices(models))
        self.assertIsNone(p.resolve("m1", "2026-06-30"))

    def test_fast_mode_swaps_the_whole_card(self):
        """Cache multipliers apply on top of fast-mode pricing, not beside it."""
        models = {"m1": [{**SIMPLE["m1"][0],
                          "fast": {"input": 20.0, "output": 200.0, "cache_write_5m": 25.0,
                                   "cache_write_1h": 40.0, "cache_read": 2.0}}]}
        p = load_prices(write_prices(models))
        self.assertEqual(p.resolve("m1", "2026-06-01", "standard").output, 100.0)
        self.assertEqual(p.resolve("m1", "2026-06-01", "fast").output, 200.0)
        self.assertEqual(p.resolve("m1", "2026-06-01", "fast").cache_read, 2.0)

    def test_null_speed_is_treated_as_standard(self):
        """Rows stored before the speed column exists must still price correctly."""
        p = load_prices(write_prices(SIMPLE))
        self.assertEqual(p.resolve("m1", "2026-06-01", None).output, 100.0)


class ComputeCostTests(unittest.TestCase):
    def setUp(self):
        self.p = load_prices(write_prices(SIMPLE))
        self.rates = self.p.resolve("m1", "2026-06-01")

    def test_each_bucket_uses_its_own_rate(self):
        cost, parts = compute_cost(
            row(input_tokens=1_000_000, output_tokens=1_000_000,
                cache_read_tokens=1_000_000, cache_write_5m_tokens=1_000_000,
                cache_write_1h_tokens=1_000_000),
            self.rates, self.p)
        self.assertAlmostEqual(parts["input"], 10.0)
        self.assertAlmostEqual(parts["output"], 100.0)
        self.assertAlmostEqual(parts["cache_read"], 1.0)
        self.assertAlmostEqual(parts["cache_write_5m"], 12.5)
        self.assertAlmostEqual(parts["cache_write_1h"], 20.0)
        self.assertAlmostEqual(cost, 143.5)

    def test_thinking_tokens_are_not_billed_twice(self):
        """thinking_tokens are a subset of output_tokens, not an addition."""
        a, _ = compute_cost(row(output_tokens=1000, thinking_tokens=0), self.rates, self.p)
        b, _ = compute_cost(row(output_tokens=1000, thinking_tokens=900), self.rates, self.p)
        self.assertEqual(a, b)

    def test_web_search_is_charged_per_request(self):
        cost, parts = compute_cost(row(web_search_requests=5), self.rates, self.p)
        self.assertAlmostEqual(parts["web_search"], 0.05)

    def test_web_fetch_is_free(self):
        cost, parts = compute_cost(row(web_fetch_requests=100), self.rates, self.p)
        self.assertEqual(parts["web_fetch"], 0.0)

    def test_zero_usage_costs_nothing(self):
        cost, _ = compute_cost(row(), self.rates, self.p)
        self.assertEqual(cost, 0.0)

    def test_breakdown_records_which_card_was_used(self):
        _, parts = compute_cost(row(output_tokens=1), self.rates, self.p)
        self.assertEqual(parts["_model"], "m1")
        self.assertEqual(parts["_effective_from"], "2000-01-01")


class LongContextTests(unittest.TestCase):
    """Some models charge more for a request whose prompt passes a threshold."""

    TIER = {"above_prompt_tokens": 100_000, "input": 50.0, "output": 500.0,
            "cache_write_5m": 62.5, "cache_write_1h": 100.0, "cache_read": 5.0}

    def cost(self, entry, speed=None, **tokens):
        p = load_prices(write_prices({"m1": [entry]}))
        return compute_cost(row(**tokens), p.resolve("m1", "2026-06-01", speed), p)

    def test_exactly_at_the_threshold_pays_base_rates(self):
        entry = {**SIMPLE["m1"][0], "long_context": self.TIER}
        cost, parts = self.cost(entry, input_tokens=100_000)
        self.assertAlmostEqual(cost, 1.0)
        self.assertNotIn("_long_context", parts)

    def test_over_the_threshold_reprices_the_whole_request(self):
        entry = {**SIMPLE["m1"][0], "long_context": self.TIER}
        cost, parts = self.cost(entry, input_tokens=100_001, output_tokens=1_000)
        self.assertAlmostEqual(cost, 100_001 / 1e6 * 50.0 + 0.5)
        self.assertTrue(parts["_long_context"])

    def test_cached_tokens_count_toward_the_prompt_but_output_does_not(self):
        entry = {**SIMPLE["m1"][0], "long_context": self.TIER}
        _, parts = self.cost(entry, input_tokens=1, cache_read_tokens=40_000,
                             cache_write_5m_tokens=30_000, cache_write_1h_tokens=30_000)
        self.assertTrue(parts["_long_context"])
        _, parts = self.cost(entry, input_tokens=1, output_tokens=200_000)
        self.assertNotIn("_long_context", parts)

    def test_fast_calls_do_not_inherit_the_standard_tier(self):
        fast = {"input": 20.0, "output": 200.0, "cache_write_5m": 25.0,
                "cache_write_1h": 40.0, "cache_read": 2.0}
        entry = {**SIMPLE["m1"][0], "long_context": self.TIER, "fast": fast}
        cost, _ = self.cost(entry, "fast", input_tokens=1_000_000)
        self.assertAlmostEqual(cost, 20.0)

    def test_incomplete_tier_is_rejected(self):
        tier = {k: v for k, v in self.TIER.items() if k != "above_prompt_tokens"}
        with self.assertRaises(PriceError):
            load_prices(write_prices({"m1": [{**SIMPLE["m1"][0], "long_context": tier}]}))


class PricesFileTests(unittest.TestCase):
    def test_rev_is_required(self):
        """Revisions are declared, so the declaration cannot be optional."""
        d = tempfile.mkdtemp()
        with open(f"{d}/prices.json", "w", encoding="utf-8") as fh:
            json.dump({"models": SIMPLE}, fh)
        with self.assertRaises(PriceError) as ctx:
            load_prices(d)
        self.assertIn("rev", str(ctx.exception))

    def test_rev_is_read_from_the_file(self):
        self.assertEqual(load_prices(write_prices(SIMPLE, rev=7)).rev, 7)

    def test_missing_file_raises(self):
        with self.assertRaises(PriceError):
            load_prices(tempfile.mkdtemp())

    def test_incomplete_rate_entry_is_rejected(self):
        d = write_prices({"m1": [{"effective_from": "2000-01-01", "input": 1.0}]})
        with self.assertRaises(PriceError):
            load_prices(d)

    def test_hash_changes_when_a_rate_changes(self):
        """The hash is what decides whether a new price_rev is needed."""
        a = load_prices(write_prices(SIMPLE))
        bumped = {"m1": [{**SIMPLE["m1"][0], "output": 101.0}]}
        b = load_prices(write_prices(bumped))
        self.assertNotEqual(a.content_hash, b.content_hash)

    def test_comments_and_formatting_do_not_change_the_hash(self):
        """Editing prose must not mint a revision or prompt a recost.

        A revision means "the rates changed". Hashing the whole file made
        rewording a note look identical to a price change.
        """
        base = {"models": SIMPLE, "server_tools": {"web_search_per_request": 0.01}}
        reworded = {
            **base,
            "meta": {"note": ["totally different text"], "retrieved": "2099-01-01"},
            "server_tools": {"web_search_per_request": 0.01,
                             "_note": "an explanatory underscore key"},
        }
        self.assertEqual(semantic_hash(base), semantic_hash(reworded))

    def test_key_order_does_not_change_the_hash(self):
        a = {"models": {"x": [{"input": 1, "output": 2}]}, "server_tools": {"b": 1, "a": 2}}
        b = {"server_tools": {"a": 2, "b": 1}, "models": {"x": [{"output": 2, "input": 1}]}}
        self.assertEqual(semantic_hash(a), semantic_hash(b))

    def test_server_tool_rate_change_does_change_the_hash(self):
        a = {"models": SIMPLE, "server_tools": {"web_search_per_request": 0.01}}
        b = {"models": SIMPLE, "server_tools": {"web_search_per_request": 0.02}}
        self.assertNotEqual(semantic_hash(a), semantic_hash(b))

class SeriesOrderTests(unittest.TestCase):
    """Order is the dashboard's colour assignment, so it is load-bearing."""

    def prices(self, *names):
        return Prices(rev=1, models={n: [] for n in names}, web_search_per_request=0.0,
                      web_fetch_per_request=0.0, content_hash="h", raw="{}", path="p")

    def test_order_is_declaration_order_reversed(self):
        p = self.prices("newest", "middle", "oldest")
        self.assertEqual(p.series_order({"oldest", "middle", "newest"}),
                         ["oldest", "middle", "newest"])

    def test_a_model_added_at_the_top_does_not_move_the_others(self):
        """The whole point: new model takes the next free colour slot."""
        before = self.prices("b", "a").series_order({"a", "b"})
        after = self.prices("c", "b", "a").series_order({"a", "b", "c"})
        self.assertEqual(after[:len(before)], before)
        self.assertEqual(after[-1], "c")

    def test_alphabetical_order_would_have_moved_them(self):
        """Guards the reason this function exists, not just its output."""
        self.assertNotEqual(sorted(["a", "b"]), sorted(["a", "b", "aa"])[:2])

    def test_date_suffixed_ids_rank_by_base_but_keep_their_own_id(self):
        """Ranked as claude-haiku-4-5, returned as the id the daily rows carry."""
        p = self.prices("claude-opus-5", "claude-haiku-4-5")
        self.assertEqual(p.series_order({"claude-opus-5", "claude-haiku-4-5-20251001"}),
                         ["claude-haiku-4-5-20251001", "claude-opus-5"])

    def test_unpriced_models_sort_last_and_never_displace_a_priced_one(self):
        p = self.prices("b", "a")
        self.assertEqual(p.series_order({"a", "b", "zzz", "mystery"}),
                         ["a", "b", "mystery", "zzz"])

    def test_models_absent_from_the_data_leave_no_gap(self):
        """A priced but unobserved model must not consume a colour slot."""
        p = self.prices("c", "b", "a")
        self.assertEqual(p.series_order({"a", "c"}), ["a", "c"])

    def test_shipped_file_puts_the_newest_model_first(self):
        """The convention is only self-enforcing if the file follows it."""
        p = load_prices(PROJECT_ROOT)
        self.assertEqual(next(iter(p.models)), "claude-opus-5-6")


class ShippedPriceTests(unittest.TestCase):
    def test_shipped_prices_file_covers_every_model_in_use(self):
        """The real prices.json must price every model this project has seen."""
        p = load_prices(PROJECT_ROOT)
        for model in ("claude-opus-5", "claude-opus-4-8", "claude-opus-4-7",
                      "claude-fable-5", "claude-haiku-4-5-20251001"):
            self.assertIsNotNone(p.resolve(model, "2026-08-01"),
                                 f"{model} has no rate entry")

    def test_shipped_rates_match_the_published_table(self):
        """Guards against a typo in a rate silently skewing every cost."""
        p = load_prices(PROJECT_ROOT)
        opus = p.resolve("claude-opus-5", "2026-08-01")
        self.assertEqual(
            (opus.input, opus.output, opus.cache_write_5m, opus.cache_write_1h, opus.cache_read),
            (5.0, 25.0, 6.25, 10.0, 0.50))
        haiku = p.resolve("claude-haiku-4-5-20251001", "2026-08-01")
        self.assertEqual(
            (haiku.input, haiku.output, haiku.cache_write_5m, haiku.cache_write_1h, haiku.cache_read),
            (1.0, 5.0, 1.25, 2.0, 0.10))
        fable = p.resolve("claude-fable-5", "2026-08-01")
        self.assertEqual((fable.input, fable.output), (10.0, 50.0))
        opus55 = p.resolve("claude-opus-5-5", "2026-09-24")
        self.assertEqual(
            (opus55.input, opus55.output, opus55.cache_write_5m,
             opus55.cache_write_1h, opus55.cache_read),
            (4.0, 20.0, 5.0, 8.0, 0.20))
        sonnet55 = p.resolve("claude-sonnet-5-5", "2026-10-06")
        self.assertEqual(
            (sonnet55.input, sonnet55.output, sonnet55.cache_write_5m,
             sonnet55.cache_write_1h, sonnet55.cache_read),
            (2.0, 10.0, 2.5, 4.0, 0.20))
        fable51 = p.resolve("claude-fable-5-1", "2026-10-07")
        self.assertEqual(
            (fable51.input, fable51.output, fable51.cache_write_5m,
             fable51.cache_write_1h, fable51.cache_read),
            (10.0, 50.0, 12.5, 20.0, 0.25))
        opus56 = p.resolve("claude-opus-5-6", "2026-12-23")
        self.assertEqual(
            (opus56.input, opus56.output, opus56.cache_write_5m,
             opus56.cache_write_1h, opus56.cache_read),
            (4.0, 20.0, 5.0, 8.0, 0.20))
        sonnet56 = p.resolve("claude-sonnet-5-6", "2026-12-23")
        self.assertEqual(
            (sonnet56.input, sonnet56.output, sonnet56.cache_write_5m,
             sonnet56.cache_write_1h, sonnet56.cache_read),
            (2.0, 10.0, 2.5, 4.0, 0.10))
        fable52 = p.resolve("claude-fable-5-2", "2026-12-23")
        self.assertEqual(
            (fable52.input, fable52.output, fable52.cache_write_5m,
             fable52.cache_write_1h, fable52.cache_read),
            (8.0, 40.0, 10.0, 16.0, 0.20))
        haiku55 = p.resolve("claude-haiku-5-5", "2026-12-23")
        self.assertEqual(
            (haiku55.input, haiku55.output, haiku55.cache_write_5m,
             haiku55.cache_write_1h, haiku55.cache_read),
            (0.10, 0.50, 0.125, 0.20, 0.01))
        long = haiku55.long_context
        self.assertEqual(haiku55.long_context_above, 100_000)
        self.assertEqual(
            (long.input, long.output, long.cache_write_5m,
             long.cache_write_1h, long.cache_read),
            (0.50, 2.50, 0.625, 1.0, 0.05))

    def test_sonnet_5_5_cache_read_cut_applies_from_its_date(self):
        """$0.20 until 2026-10-07, $0.10 from then on; nothing else moved."""
        p = load_prices(PROJECT_ROOT)
        before = p.resolve("claude-sonnet-5-5", "2026-10-06")
        after = p.resolve("claude-sonnet-5-5", "2026-10-07")
        self.assertEqual((before.cache_read, after.cache_read), (0.20, 0.10))
        for key in ("input", "output", "cache_write_5m", "cache_write_1h"):
            self.assertEqual(getattr(before, key), getattr(after, key), msg=key)

    def test_cache_read_exceptions_are_each_stated_explicitly(self):
        """Some models discount cache reads below the usual 0.1x of base input.

        Listed one by one rather than folded into the rule below, so adding a
        model cannot quietly inherit an exception it was never granted. Cache
        WRITES take the standard multipliers on all of them.
        """
        p = load_prices(PROJECT_ROOT)
        for model, mult in (("claude-opus-5-6", 0.05), ("claude-opus-5-5", 0.05),
                            ("claude-sonnet-5-6", 0.05), ("claude-sonnet-5-5", 0.05),
                            ("claude-fable-5-2", 0.025), ("claude-fable-5-1", 0.025)):
            r = p.resolve(model, "2026-12-23")
            self.assertAlmostEqual(r.cache_read, r.input * mult, msg=model)
            self.assertAlmostEqual(r.cache_write_5m, r.input * 1.25, msg=model)
            self.assertAlmostEqual(r.cache_write_1h, r.input * 2.0, msg=model)

    def test_opus_5_5_and_5_6_fast_mode_rates(self):
        """Fast mode is a whole rate card; cache multipliers apply on top of it."""
        p = load_prices(PROJECT_ROOT)
        for model in ("claude-opus-5-5", "claude-opus-5-6"):
            f = p.resolve(model, "2026-12-23", "fast")
            self.assertEqual((f.input, f.output), (8.0, 40.0), msg=model)
            self.assertAlmostEqual(f.cache_write_5m, 10.0, msg=model)
            self.assertAlmostEqual(f.cache_write_1h, 16.0, msg=model)
            self.assertAlmostEqual(f.cache_read, f.input * 0.05, msg=model)

    def test_fable_5_2_fast_mode_rates(self):
        p = load_prices(PROJECT_ROOT)
        f = p.resolve("claude-fable-5-2", "2026-12-23", "fast")
        self.assertEqual(
            (f.input, f.output, f.cache_write_5m, f.cache_write_1h, f.cache_read),
            (16.0, 80.0, 20.0, 32.0, 0.40))

    def test_shipped_cache_multipliers_hold(self):
        """1.25x / 2.0x / 0.1x of base input, per the published table.

        The models with cheaper cache reads are covered above. Sonnet 5.5 is here
        because this checks a date before its cut.
        """
        p = load_prices(PROJECT_ROOT)
        for model in ("claude-opus-5", "claude-fable-5", "claude-haiku-4-5",
                      "claude-sonnet-5", "claude-sonnet-5-5", "claude-haiku-5-5"):
            r = p.resolve(model, "2026-08-01")
            self.assertAlmostEqual(r.cache_write_5m, r.input * 1.25, msg=model)
            self.assertAlmostEqual(r.cache_write_1h, r.input * 2.0, msg=model)
            self.assertAlmostEqual(r.cache_read, r.input * 0.1, msg=model)


if __name__ == "__main__":
    unittest.main(verbosity=2)
