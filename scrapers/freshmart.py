from typing import Any, Dict, List
import requests
from .base import RawCandidate


class FreshMartScraper:
    def __init__(self, store_cfg: Dict[str, Any]):
        self.store_id = store_cfg["id"]
        self.scraper_cfg = store_cfg["scraper"]
        self.endpoint = self.scraper_cfg["endpoint"]
        self.storefront_url = self.scraper_cfg.get("storefront_url", "https://online.freshmartpr.com").rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9,es;q=0.8",
            "Content-Type": "application/json",
            "Origin": self.storefront_url,
            "Referer": f"{self.storefront_url}/online/freshmartaguadilla/shop/all",
        })

    def search(self, query: str) -> List[RawCandidate]:
        return self.search_many([query]).get(query, [])

    def search_many(self, queries: List[str]) -> Dict[str, List[RawCandidate]]:
        results_map: Dict[str, List[RawCandidate]] = {q: [] for q in queries}
        if not queries:
            return results_map

        pagination = self.scraper_cfg.get("pagination", {})
        take = pagination.get("take", 40)
        max_pages = pagination.get("max_pages", 3)
        use_fuzzy = self.scraper_cfg.get("default_payload", {}).get("useFuzzyMatching", False)

        for idx, q in enumerate(queries):
            all_cands: List[RawCandidate] = []
            for page in range(max_pages):
                payload = {
                    "SearchText": q,
                    "Take": take,
                    "Skip": page * take,
                    "FeaturedProductTake": pagination.get("featuredproducttake", 7),
                    "UseFuzzyMatching": use_fuzzy,
                }
                data = self._fetch_via_requests(payload)
                if not data:
                    break

                result_obj = data.get("Result") if isinstance(data.get("Result"), dict) else data
                batch = result_obj.get("Products") or result_obj.get("products") or []
                if not batch:
                    break

                if idx == 0 and page == 0 and batch:
                    total_recs = data.get("Meta", {}).get("Pagination", {}).get("TotalNumberOfRecords")
                    print(f"[FreshMart] Search '{q}' matched {total_recs} total records. Sample keys: {list(batch[0].keys())}")

                all_cands.extend(self._parse_products(batch))

                if len(batch) < take:
                    break

            results_map[q] = all_cands
            print(f"[FreshMart] '{q}' -> {len(all_cands)} candidates")

        return results_map

    def _fetch_via_requests(self, payload: Dict[str, Any]) -> Any:
        try:
            resp = self.session.post(self.endpoint, json=payload, timeout=15)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            print(f"[FreshMart] HTTP error for '{payload.get('SearchText')}': {exc}")
            return None

    def _get_ci(self, d: Dict[str, Any], *keys: str) -> Any:
        """Case-insensitive dictionary lookup."""
        lower_map = {k.lower(): v for k, v in d.items()}
        for k in keys:
            if k.lower() in lower_map and lower_map[k.lower()] is not None:
                return lower_map[k.lower()]
        return None

    def _parse_products(self, batch: List[Dict[str, Any]]) -> List[RawCandidate]:
        candidates: List[RawCandidate] = []
        for prod in batch:
            raw_price = self._get_ci(prod, "Price", "RegularPrice", "UnitPrice", "RetailPrice") or 0
            if isinstance(raw_price, dict):
                raw_price = self._get_ci(raw_price, "Amount", "Value") or 0
            reg_price = float(raw_price or 0.0)

            sale_raw = self._get_ci(prod, "SalePrice", "PromoPrice", "SpecialPrice", "DiscountPrice")
            if isinstance(sale_raw, dict):
                sale_raw = self._get_ci(sale_raw, "Amount", "Value")
            sale_price = float(sale_raw) if sale_raw and float(sale_raw) > 0 else None

            if reg_price <= 0 and not sale_price:
                continue

            name = str(self._get_ci(prod, "Name", "Title", "Description") or "").strip()
            upc = str(self._get_ci(prod, "Upc", "Plu", "Barcode", "Sku", "UpcCode") or "")
            prod_id = str(self._get_ci(prod, "Id", "ProductId") or "")
            in_stock_val = self._get_ci(prod, "InStock", "IsAvailable", "Available")
            in_stock = True if in_stock_val is None else bool(in_stock_val)

            candidates.append(
                RawCandidate(
                    store_id=self.store_id,
                    product_id=prod_id,
                    name=name,
                    price=reg_price,
                    sale_price=sale_price,
                    upc_or_plu=upc,
                    in_stock=in_stock,
                )
            )
        return candidates