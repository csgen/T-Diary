"""Cost computation and rate-table versioning.

Two independent time axes:

  effective_from   when a price applied to USAGE      -- inside prices.json
  rev              when we RECORDED that price        -- the price_rev table

Editing prices.json never rewrites history. Cost is computed once at ingest and
frozen into the row; only an explicit `recost` changes it, and the superseded
revision's full snapshot is retained so "why did June change?" stays answerable.

Cost here is NOTIONAL -- what the usage would have cost at API list rates. Our
tracked accounts are typically subscription-billed, so it is an intensity metric.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass

PRICES_NAME = "prices.json"
PER_MILLION = 1_000_000
RATE_KEYS = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read")

# Model ids in the JSONL are pinned snapshots and sometimes carry a date suffix
# (claude-haiku-4-5-20251001), while the price table is keyed by the base id.
_DATE_SUFFIX = re.compile(r"-\d{8}$")


class PriceError(Exception):
    """prices.json is missing or malformed."""


class PriceRevConflict(PriceError):
    """The rates changed but `rev` was not bumped.

    Revisions are declared by hand, not inferred from the file, so nothing
    happens when comments are reworded or the file is reformatted. The one
    thing that must not happen is two different rate tables sharing a revision
    number: the stored costs would then be unauditable, because the snapshot
    behind them no longer matches what produced them.
    """


def semantic_hash(data: dict) -> str:
    """Fingerprint of the parts of prices.json that can change a cost.

    NOT used to decide the revision number -- that is declared by hand in the
    file's `rev` field. This exists only as an integrity check: it catches a
    rate edited without bumping `rev`, which would leave stored costs pointing
    at a snapshot that no longer explains them.

    Only `models` and `server_tools` are covered, canonically serialized, so
    rewording notes or reformatting the file changes nothing.
    """
    payload = {
        "models": data.get("models") or {},
        "server_tools": {k: v for k, v in (data.get("server_tools") or {}).items()
                         if not k.startswith("_")},
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class RateCard:
    """The five per-MTok rates that apply to one call."""

    model: str
    effective_from: str
    input: float
    output: float
    cache_write_5m: float
    cache_write_1h: float
    cache_read: float
    speed: str = "standard"
    # Rates for the whole request once its prompt exceeds long_context_above.
    long_context: RateCard | None = None
    long_context_above: int = 0


@dataclass(slots=True)
class Prices:
    rev: int
    models: dict[str, list[dict]]
    web_search_per_request: float
    web_fetch_per_request: float
    content_hash: str
    raw: str
    path: str

    def normalize(self, model: str) -> str:
        """Map a pinned snapshot id onto its price-table key."""
        if model in self.models:
            return model
        stripped = _DATE_SUFFIX.sub("", model)
        return stripped if stripped in self.models else model

    def series_order(self, observed) -> list[str]:
        """Observed model ids in the order the dashboard assigns colours.

        Declaration order in prices.json, REVERSED. The dashboard colours by
        position, so this order is the colour assignment, and reversing it means
        a model added at the TOP of the file lands at the END here and takes the
        next free slot -- every model already on screen keeps its colour.

        Alphabetical order did not have that property: a future
        `claude-mythos-5` sorts between haiku and opus and would repaint every
        Opus below it, so a chart the user had learned would silently change
        meaning. Hence the convention: NEW MODELS GO AT THE TOP OF prices.json.

        Ids the table does not price keep a stable place of their own, after the
        known ones, so an unpriced model never displaces a priced one.
        """
        rank = {name: i for i, name in enumerate(reversed(list(self.models)))}
        known, unknown = [], []
        for model in observed:
            (known if self.normalize(model) in rank else unknown).append(model)
        known.sort(key=lambda m: rank[self.normalize(m)])
        return known + sorted(unknown)

    def resolve(self, model: str, on_date: str, speed: str | None = None) -> RateCard | None:
        """The rate card in force for `model` on `on_date`.

        Returns None for an unknown model rather than guessing -- an unpriced row
        is stored with cost NULL and surfaced by `verify`, never silently 0.
        """
        entries = self.models.get(self.normalize(model))
        if not entries:
            return None
        applicable = [e for e in entries if e.get("effective_from", "") <= on_date]
        if not applicable:
            return None
        entry = max(applicable, key=lambda e: e.get("effective_from", ""))

        # Fast mode is a premium tier on some models; caching multipliers apply
        # on top of it, so the whole card is swapped rather than scaled.
        if speed and speed != "standard" and isinstance(entry.get(speed), dict):
            card = {**entry, **entry[speed]}
            # Only a tier declared inside the fast card applies to fast calls;
            # inheriting the standard one would price them below fast rates.
            long_context = entry[speed].get("long_context")
        else:
            card = entry
            long_context = entry.get("long_context")

        def rate_card(rates: dict, **extra) -> RateCard:
            return RateCard(
                model=self.normalize(model),
                effective_from=entry.get("effective_from", ""),
                speed=speed or "standard",
                **{key: float(rates[key]) for key in RATE_KEYS},
                **extra,
            )

        if not long_context:
            return rate_card(card)
        return rate_card(card, long_context=rate_card(long_context),
                         long_context_above=int(long_context["above_prompt_tokens"]))


def find_prices(root_dir: str) -> str:
    return f"{root_dir}/{PRICES_NAME}"


def load_prices(root_dir: str) -> Prices:
    path = find_prices(root_dir)
    if not os.path.exists(path):
        raise PriceError(f"no {PRICES_NAME} found at {path}")
    with open(path, "rb") as fh:
        raw_bytes = fh.read()
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except ValueError as exc:
        raise PriceError(f"{path}: invalid JSON ({exc})") from exc

    rev = data.get("rev")
    if not isinstance(rev, int) or rev < 1:
        raise PriceError(
            f'{path}: needs a top-level integer "rev" (1 or greater). '
            f"Revisions are declared, not inferred: bump it yourself when you "
            f"change a rate, and leave it alone for comment or formatting edits."
        )

    models = data.get("models") or {}
    if not models:
        raise PriceError(f"{path}: no 'models' section")
    for name, entries in models.items():
        if not isinstance(entries, list) or not entries:
            raise PriceError(f"{path}: model {name!r} has no rate entries")
        for e in entries:
            for key in RATE_KEYS:
                if key not in e:
                    raise PriceError(f"{path}: model {name!r} entry is missing {key!r}")
            for card in (e, e.get("fast") or {}):
                tier = card.get("long_context")
                if tier is None:
                    continue
                for key in ("above_prompt_tokens", *RATE_KEYS):
                    if key not in tier:
                        raise PriceError(
                            f"{path}: model {name!r} long_context is missing {key!r}")

    tools = data.get("server_tools") or {}
    return Prices(
        rev=rev,
        models=models,
        web_search_per_request=float(tools.get("web_search_per_request", 0.0)),
        web_fetch_per_request=float(tools.get("web_fetch_per_request", 0.0)),
        # Integrity check only; the revision number comes from `rev` above.
        content_hash=semantic_hash(data),
        raw=raw_bytes.decode("utf-8"),
        path=path,
    )


def compute_cost(row, rates: RateCard, prices: Prices) -> tuple[float, dict]:
    """Cost in USD for one API call, plus a per-component breakdown.

    `row` is anything with the token attributes -- a parsed UsageRecord or a
    sqlite3.Row. thinking_tokens are deliberately NOT added: they are already a
    subset of output_tokens, and counting them again would inflate every
    thinking-heavy call.
    """
    def get(name: str) -> int:
        if isinstance(row, dict) or hasattr(row, "keys"):
            return int(row[name] or 0)
        return int(getattr(row, name, 0) or 0)

    # The tier is chosen per request by its full prompt, cached tokens included,
    # and reprices every token in it, not just those past the threshold.
    prompt_tokens = sum(get(name) for name in (
        "input_tokens", "cache_read_tokens",
        "cache_write_5m_tokens", "cache_write_1h_tokens"))
    long_context = rates.long_context is not None and prompt_tokens > rates.long_context_above
    if long_context:
        rates = rates.long_context

    parts = {
        "input": get("input_tokens") / PER_MILLION * rates.input,
        "output": get("output_tokens") / PER_MILLION * rates.output,
        "cache_read": get("cache_read_tokens") / PER_MILLION * rates.cache_read,
        "cache_write_5m": get("cache_write_5m_tokens") / PER_MILLION * rates.cache_write_5m,
        "cache_write_1h": get("cache_write_1h_tokens") / PER_MILLION * rates.cache_write_1h,
        "web_search": get("web_search_requests") * prices.web_search_per_request,
        "web_fetch": get("web_fetch_requests") * prices.web_fetch_per_request,
    }
    total = sum(parts.values())
    parts["_model"] = rates.model
    parts["_speed"] = rates.speed
    parts["_effective_from"] = rates.effective_from
    if long_context:
        parts["_long_context"] = True
    return total, parts
