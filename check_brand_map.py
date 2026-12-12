"""
Sanity gate for a freshly scraped brand_model_map.json.

The variant scrape only visits what the map lists, so a map that came back short (compare page
changed, throttled, a brand dropdown that failed to load) would quietly shrink the whole
snapshot. Exit 0 when the new map is comparable to the current one, 1 otherwise.

Usage: python check_brand_map.py CURRENT_MAP NEW_MAP
"""

import json
import sys
from typing import Dict, List

MIN_BRAND_RATIO = 0.85
MIN_MODEL_RATIO = 0.85
MIN_VARIANT_RATIO = 0.85


def check_brand_map(current: Dict, new: Dict, min_brand_ratio: float = MIN_BRAND_RATIO,
                    min_model_ratio: float = MIN_MODEL_RATIO,
                    min_variant_ratio: float = MIN_VARIANT_RATIO) -> List[str]:
    """Problems with `new` relative to `current`; empty when it is safe to use."""
    problems = []
    current_models = sum(len(models) for models in current.values())
    new_models = sum(len(models) for models in new.values())
    current_variants = _variant_count(current)
    new_variants = _variant_count(new)
    if len(new) < min_brand_ratio * len(current) or not new:
        problems.append(f"new map has {len(new)} brands vs {len(current)}; need >= {min_brand_ratio:.0%}")
    if new_models < min_model_ratio * current_models or not new_models:
        problems.append(f"new map has {new_models} models vs {current_models}; need >= {min_model_ratio:.0%}")
    if new_variants < min_variant_ratio * current_variants or not new_variants:
        problems.append(f"new map has {new_variants} variants vs {current_variants}; need >= {min_variant_ratio:.0%}")
    return problems


def _variant_count(brand_map: Dict) -> int:
    return sum(len(variants) for models in brand_map.values() for variants in models.values())


def main(argv: List[str]) -> int:
    with open(argv[0], encoding="utf-8") as f:
        current = json.load(f)
    with open(argv[1], encoding="utf-8") as f:
        new = json.load(f)
    problems = check_brand_map(current, new)
    print("\n".join(problems) if problems else
          f"ok: {len(new)} brands, {sum(len(m) for m in new.values())} models, {_variant_count(new)} variants")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
