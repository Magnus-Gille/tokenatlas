"""Energy estimate: an order-of-magnitude proxy computed from token counts, never a measurement.

The constants are the README's "Energy estimation methodology" mid estimates (mWh per 1,000 tokens); the stated uncertainty is at least a factor of
3 in each direction. Every request gets a multiplier relative to the Opus-anchored constants and a `factor_source`:
  'tier'                          Claude haiku / sonnet / opus (project order-of-magnitude multipliers).
  'vendor:google:2025-08-21'      a Gemini model (provider google): Google's published median Gemini Apps text prompt, 0.24 Wh (comprehensive boundary).
  'vendor:openai:2025-06-10'      an OpenAI GPT model: OpenAI's published average ChatGPT query, 0.34 Wh (Sam Altman, "The Gentle Singularity": a blog
                                  statement with no methodology and no stated boundary). The provider goes through credits.json `provider_aliases`
                                  (Pi's `openai-codex` counts as `openai`, like Codex). Only model names starting `gpt-` (after an optional `vendor/`)
                                  match; open-weights `gpt-oss*` is excluded, and the o-series / codex-mini names are not (the alias map does not
                                  treat them as ChatGPT models), so they stay on the fallback.
  'fallback'                      any other model: factor 1.0 (the Opus level), which likely overstates; no factor is invented.
A vendor figure is per prompt, the framework is per 1,000 tokens, and neither vendor states the prompt's token count. So the figure is converted to a
factor RELATIVE to the Opus anchor: factor = vendor Wh per prompt / Opus-anchored energy of a reference prompt (REFERENCE_PROMPT, an assumption of this
project, not a vendor number). Tiers stay comparable and the token mix of each real request still sets its size. A different reference prompt rescales
the factor inversely, which sits inside the stated factor-3 uncertainty. Reasoning tokens are a subset of output (as in pricing) and are not counted again.
"""
import math

from . import credits

PER_1K = dict(fresh_input=390, output=1400, cache_read=15, cache_write=490)  # mWh per 1,000 tokens
TIERS = dict(haiku=0.3, sonnet=0.6, opus=1.0)
REFERENCE_PROMPT = dict(fresh_input=500, output=400)  # assumed token mix of the vendors' "typical prompt" (neither vendor states one)
REFERENCE_MWH = sum(n / 1000 * PER_1K[k] for k, n in REFERENCE_PROMPT.items())  # Opus-anchored energy of that prompt: 755 mWh
VENDORS = {  # provider -> (model keyword, source id, published mWh per prompt)
    'google': ('gemini', 'vendor:google:2025-08-21', 240),
    'openai': ('gpt', 'vendor:openai:2025-06-10', 340),
}
VENDOR_FACTORS = {p: round(v[2] / REFERENCE_MWH, 2) for p, v in VENDORS.items()}  # google 0.32, openai 0.45
UNCERTAINTY = 3  # low = mid / 3, high = mid x 3
UNITS = ((1e9, 'MWh'), (1e6, 'kWh'), (1e3, 'Wh'), (1, 'mWh'))  # in mWh

# Optional US-grid order-of-magnitude reference factors (TOKEN-247).
# Direct and indirect water are reported separately and MUST NOT be summed.
WATER_DIRECT_L_PER_KWH = (0.3, 1.1)  # OpenAI 2026 mean (0.97 mL / 2.9 Wh) to Google Elsworth 2025 (0.26 mL / 0.24 Wh)
WATER_INDIRECT_L_PER_KWH = (2.0, 3.8)  # OpenAI 2026, US grid, without / with hydropower
CO2E_KG_PER_KWH = (0.45, 0.52)  # OpenAI 2026, US grid location-based (0.15 g / 0.33 Wh to 1.5 g / 2.9 Wh)


def tier(provider: str | None, model: str | None) -> str | None:
    """'haiku', 'sonnet' or 'opus' for an Anthropic model whose id names a tier, else None (unweighted)."""
    m = (model or '').lower()
    return next((k for k in TIERS if k in m), None) if (provider or '').lower() == 'anthropic' else None


def factor(provider: str | None, model: str | None) -> tuple[float, str]:
    """(multiplier, factor_source): 'tier', a 'vendor:<name>:<date>' id, or 'fallback' (1.0, the Opus level, for a model with no published data)."""
    t = tier(provider, model)
    if t is not None:
        return TIERS[t], 'tier'
    p, m = (provider or '').lower(), (model or '').lower()
    p = (credits.packaged().get('provider_aliases') or {}).get(p, p)
    if p in VENDORS and _is_vendor_model(p, m):
        return VENDOR_FACTORS[p], VENDORS[p][1]
    return 1.0, 'fallback'


def _is_vendor_model(p: str, m: str) -> bool:
    """Gemini: the name contains 'gemini'. OpenAI: the name (after an optional 'vendor/' prefix) starts 'gpt-' and is not open-weights gpt-oss."""
    if p == 'openai':
        name = m.rsplit('/', 1)[-1]
        return name.startswith('gpt-') and not name.startswith('gpt-oss')
    return VENDORS[p][0] in m


def multiplier(provider: str | None, model: str | None) -> tuple[float, bool]:
    """(multiplier, weighted): weighted is False only for the fallback (factor 1.0, no tier and no published vendor figure)."""
    mult, source = factor(provider, model)
    return mult, source != 'fallback'


def parts(tokens: dict[str, int | None], mult: float = 1.0) -> dict[str, float]:
    """Mid estimate in mWh per token class for one observation's token counters (an unknown counter is 0)."""
    return {k: mult * (tokens.get(k) or 0) / 1000 * e for k, e in PER_1K.items()}


def mid_mwh(tokens: dict[str, int | None], mult: float = 1.0) -> float:
    return sum(parts(tokens, mult).values())


def no_cache_mwh(parts_by_class: dict[str, float]) -> float:
    """Sensitivity scenario (OpenAI-style boundary): cache_read tokens carry zero energy."""
    return sum(v for k, v in parts_by_class.items() if k != 'cache_read')


def environmental_reference(energy_mwh: float) -> dict[str, object]:
    """Optional order-of-magnitude US-grid reference ranges for an energy estimate in mWh.

    Direct and indirect water are reported separately and MUST NOT be summed.
    """
    kwh = energy_mwh / 1e6
    return {
        'water_direct_l': {'low': kwh * WATER_DIRECT_L_PER_KWH[0], 'high': kwh * WATER_DIRECT_L_PER_KWH[1]},
        'water_indirect_l': {'low': kwh * WATER_INDIRECT_L_PER_KWH[0], 'high': kwh * WATER_INDIRECT_L_PER_KWH[1]},
        'co2e_kg': {'low': kwh * CO2E_KG_PER_KWH[0], 'high': kwh * CO2E_KG_PER_KWH[1]},
        'factors': {
            'water_direct_l_per_kwh': list(WATER_DIRECT_L_PER_KWH),
            'water_indirect_l_per_kwh': list(WATER_INDIRECT_L_PER_KWH),
            'co2e_kg_per_kwh': list(CO2E_KG_PER_KWH),
        },
        'scope': 'us_grid_only',
        'sum_water': False,
    }


def bounds(mid: float) -> tuple[float, float]:
    """(low, high) in mWh: the stated uncertainty of at least a factor of 3 in each direction."""
    return mid / UNCERTAINTY, mid * UNCERTAINTY


def snap(mwh: float) -> float:
    """Nearest 1, 2, 5 or 10 times a power of ten (boundaries at log10 fractions 0.15, 0.5, 0.85 as in the retired statusline.py); below 1 mWh unchanged."""
    if mwh < 1:
        return mwh
    decade = math.floor(math.log10(mwh))
    frac = math.log10(mwh) - decade
    return (1 if frac < 0.15 else 2 if frac < 0.5 else 5 if frac < 0.85 else 10) * 10 ** decade


def fmt(mwh: float) -> str:
    """'~2 Wh', '~500 mWh', '<1 mWh', '0 mWh': the snapped value in the largest unit that keeps it >= 1."""
    if mwh <= 0:
        return '0 mWh'
    if mwh < 1:
        return '<1 mWh'
    v = snap(mwh)
    scale, unit = next(u for u in UNITS if v >= u[0])
    return f'~{v / scale:g} {unit}'
