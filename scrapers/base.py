import re
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional

UNIT_CONVERSIONS = {
    "lb": 16.0, "lbs": 16.0, "pound": 16.0, "pounds": 16.0,
    "oz": 1.0, "ounce": 1.0, "ounces": 1.0,
    "g": 0.035274, "kg": 35.274,
    "gal": 128.0, "gallon": 128.0, "half gallon": 64.0,
    "qt": 32.0, "quart": 32.0, "pt": 16.0, "pint": 16.0,
    "fl oz": 1.0, "fl_oz": 1.0, "ml": 0.033814, "l": 33.814,
}


@dataclass
class RawCandidate:
    store_id: str
    product_id: str
    name: str
    price: float
    sale_price: Optional[float] = None
    upc_or_plu: str = ""
    in_stock: bool = True
    size_text: str = ""

    @property
    def effective_price(self) -> float:
        return self.sale_price if (self.sale_price and self.sale_price > 0) else self.price

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["effective_price"] = self.effective_price
        return d


def normalize_upc(code: Optional[str]) -> str:
    if not code:
        return ""
    return re.sub(r"\D", "", str(code)).lstrip("0")


def normalize_text(text: str) -> str:
    """Lowercases and strips punctuation so 'Plants, 16 oz' matches 'PLANTS 16 OZ'."""
    cleaned = re.sub(r"[^a-z0-9\s]", " ", str(text).lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def title_fingerprint(name: str) -> str:
    """Builds a canonical token key for grouping identical products across stores."""
    clean = normalize_text(name)
    clean = re.sub(r"\b\d+\s*g\b", "", clean)
    stop_words = {"from", "the", "and", "with", "of", "in", "by", "ct", "pk"}
    tokens = []
    for tok in clean.split():
        if tok not in stop_words and tok not in tokens:
            tokens.append(tok)
    return " ".join(tokens[:6])


def infer_base_quantity(name: str, fallback_qty: float = 16.0, fallback_unit: str = "oz") -> tuple[float, str]:
    lower = name.lower()
    if "half gallon" in lower:
        return 64.0, "fl_oz"

    match = re.search(r"(\d+(?:\.\d+)?)\s*(fl\s*oz|oz|lbs?|pounds?|g|kg|ml|l)\b", lower)
    if match:
        val = float(match.group(1))
        unit = re.sub(r"\s+", " ", match.group(2))
        if unit in UNIT_CONVERSIONS:
            target_unit = (
                "fl_oz"
                if unit in {"gal", "gallon", "half gallon", "qt", "quart", "pt", "pint", "fl oz", "fl_oz", "ml", "l"}
                else "oz"
            )
            return round(val * UNIT_CONVERSIONS[unit], 2), target_unit

    return fallback_qty, fallback_unit


def match_candidate(item_cfg: Dict[str, Any], candidates: List[RawCandidate]) -> Optional[tuple[RawCandidate, str]]:
    pref_id = item_cfg.get("preferred_id")
    target_upc = normalize_upc(item_cfg.get("upc_or_plu"))
    keywords = [normalize_text(kw) for kw in item_cfg.get("match_name_contains", []) if normalize_text(kw)]
    excludes = [normalize_text(ex) for ex in item_cfg.get("exclude_name_contains", []) if normalize_text(ex)]

    def is_excluded(cand: RawCandidate) -> bool:
        if not excludes:
            return False
        title = normalize_text(cand.name)
        return any(ex in title for ex in excludes)

    # 1. Exact ID match
    if pref_id:
        for c in candidates:
            if c.product_id == str(pref_id) and not is_excluded(c):
                return c, "preferred_id"

    # 2. UPC / PLU match
    if target_upc:
        for c in candidates:
            if normalize_upc(c.upc_or_plu) == target_upc and not is_excluded(c):
                return c, "upc_or_plu"

    # 3. Strict keyword subset match
    if keywords:
        for c in candidates:
            if is_excluded(c):
                continue
            title = normalize_text(c.name)
            if all(kw in title for kw in keywords):
                return c, "match_name_contains"

    return None