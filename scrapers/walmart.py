import json
import random
import re
from typing import Any, Dict, List
from bs4 import BeautifulSoup
from .base import RawCandidate


class WalmartScraper:
    def __init__(self, store_cfg: Dict[str, Any]):
        self.store_id = store_cfg["id"]
        self.scraper_cfg = store_cfg["scraper"]
        self.base_url = self.scraper_cfg.get("base_url", "https://www.walmart.com").rstrip("/")
        self.store_number = str(self.scraper_cfg.get("store_number", "2085"))
        self.cdp_url = self.scraper_cfg.get("cdp_url", "http://127.0.0.1:9222")

    def search(self, query: str) -> List[RawCandidate]:
        return self.search_many([query]).get(query, [])

    def search_many(self, queries: List[str]) -> Dict[str, List[RawCandidate]]:
        results_map: Dict[str, List[RawCandidate]] = {q: [] for q in queries}
        if not queries:
            return results_map

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            print("[Walmart] Playwright not installed.")
            return results_map

        with sync_playwright() as p:
            try:
                browser = p.chromium.connect_over_cdp(self.cdp_url, timeout=4000)
            except Exception:
                print(
                    f"[Walmart:#{self.store_number}] Chrome debug session not running at {self.cdp_url}. "
                    "Skipping Walmart so FreshMart & Pueblo complete immediately."
                )
                return results_map

            context = browser.contexts[0] if browser.contexts else browser.new_context()
            existing_pages = [pg for pg in context.pages if "walmart.com" in pg.url]
            page = existing_pages[0] if existing_pages else context.new_page()
            created_new_tab = len(existing_pages) == 0

            captured_payloads: List[Dict[str, Any]] = []

            def handle_response(resp):
                try:
                    url = resp.url.lower()
                    if resp.status == 200 and ("graphql/search" in url or "/search?" in url) and "json" in resp.headers.get("content-type", ""):
                        captured_payloads.append(resp.json())
                except Exception:
                    pass

            page.on("response", handle_response)

            try:
                for q in queries:
                    captured_payloads.clear()
                    try:
                        search_url = f"{self.base_url}/search?q={q.replace(' ', '+')}&stores={self.store_number}"
                        page.goto(search_url, wait_until="domcontentloaded", timeout=25000)

                        # Wait for main search product tiles to finish hydrating in the DOM
                        try:
                            page.wait_for_selector("[data-testid='item-stack'] [data-item-id], [data-item-id]", timeout=7000)
                        except Exception:
                            pass
                        page.wait_for_timeout(random.randint(1800, 2800))

                        html = page.content()
                        if "robot or human" in html.lower() or "px-captcha" in html.lower():
                            print(
                                f"[Walmart:#{self.store_number}] Verification triggered on '{q}'. "
                                "Solve it manually in your Chrome window, browse 1 item, then re-sync."
                            )
                            break

                        # 1. Prefer live hydrated DOM inside Walmart's main item-stack (exact visual order)
                        cands = self._parse_hydrated_grid(html)

                        # 2. Fallback to intercepted GraphQL Search JSON if DOM selectors differ
                        if not cands:
                            for payload in captured_payloads:
                                cands = self._extract_from_search_json(payload)
                                if cands:
                                    break

                        # 3. Final fallback to __NEXT_DATA__ searchResult.itemStacks
                        if not cands:
                            cands = self._parse_next_data(html)

                        results_map[q] = cands
                        print(f"[Walmart:#{self.store_number}] '{q}' -> {len(cands)} candidates")
                    except Exception as q_exc:
                        print(f"[Walmart:#{self.store_number}] Query '{q}' failed: {q_exc}")
            finally:
                try:
                    page.remove_listener("response", handle_response)
                except Exception:
                    pass
                if created_new_tab:
                    try:
                        page.close()
                    except Exception:
                        pass

        return results_map

    def _parse_hydrated_grid(self, html: str) -> List[RawCandidate]:
        """Reads hydrated product tiles from Walmart's main search result grid, excluding recommendation carousels."""
        soup = BeautifulSoup(html, "html.parser")
        candidates: List[RawCandidate] = []
        seen = set()
        price_re = re.compile(r"\$\s*(\d+\.\d{2})")

        # Target Walmart's primary search results container if present
        main_stack = soup.select_one("[data-testid='item-stack']") or soup
        tiles = main_stack.select("[data-item-id]")

        for tile in tiles:
            # Skip any tile inside a horizontal recommendation/carousel shelf
            parent_text = " ".join(
                (p.get("aria-label") or "") + " " + (p.get("data-testid") or "")
                for p in tile.parents
                if p.name in {"section", "div"}
            ).lower()
            if any(skip in parent_text for skip in ("carousel", "also like", "also viewed", "sponsored-products")):
                continue

            item_id = str(tile.get("data-item-id", "")).strip()
            if not item_id or item_id in seen:
                continue

            title_el = (
                tile.select_one("[data-automation-id='product-title']")
                or tile.select_one("span.w_iUH7")
                or tile.select_one("a[link-identifier] span")
            )
            price_el = (
                tile.select_one("[data-automation-id='product-price']")
                or tile.select_one("[itemprop='price']")
            )

            name = title_el.get_text(" ", strip=True) if title_el else ""
            price_text = price_el.get_text(" ", strip=True) if price_el else tile.get_text(" ", strip=True)
            prices = [float(m) for m in price_re.findall(price_text)]

            if not name or not prices:
                continue

            seen.add(item_id)
            reg_price = max(prices)
            sale_price = min(prices) if len(prices) > 1 and min(prices) < reg_price else None

            candidates.append(
                RawCandidate(
                    store_id=self.store_id,
                    product_id=item_id,
                    name=name,
                    price=reg_price,
                    sale_price=sale_price,
                    in_stock=True,
                )
            )

        return candidates

    def _extract_from_search_json(self, root: Dict[str, Any]) -> List[RawCandidate]:
        search_result = (
            root.get("data", {}).get("search", {}).get("searchResult")
            or root.get("props", {}).get("pageProps", {}).get("initialData", {}).get("searchResult")
            or {}
        )
        item_stacks = search_result.get("itemStacks", [])
        candidates: List[RawCandidate] = []
        seen_ids = set()

        for stack in item_stacks:
            if not isinstance(stack, dict):
                continue
            stack_title = str(stack.get("title") or "").lower()
            if any(skip in stack_title for skip in ("may also like", "also viewed", "inspired by", "sponsored")):
                continue

            for node in stack.get("items", []):
                if not isinstance(node, dict):
                    continue
                typename = str(node.get("__typename") or "")
                if typename and "Product" not in typename:
                    continue

                us_id = node.get("usItemId") or node.get("id")
                name = node.get("name")
                price_info = node.get("priceInfo")
                if not (us_id and name and isinstance(price_info, dict)):
                    continue

                curr_val = (price_info.get("currentPrice") or {}).get("price")
                was_val = (price_info.get("wasPrice") or {}).get("price")
                if curr_val is None:
                    continue

                try:
                    eff_price = float(curr_val)
                    reg_price = float(was_val) if (was_val and float(was_val) > eff_price) else eff_price
                    sale_price = eff_price if reg_price > eff_price else None
                    item_id_str = str(us_id)
                    if eff_price > 0 and item_id_str not in seen_ids:
                        seen_ids.add(item_id_str)
                        upc = str(node.get("upc") or node.get("gtin13") or "")
                        avail = str(node.get("availabilityStatusV2", {}).get("value", "IN_STOCK")).upper()
                        candidates.append(
                            RawCandidate(
                                store_id=self.store_id,
                                product_id=item_id_str,
                                name=str(name).strip(),
                                price=reg_price,
                                sale_price=sale_price,
                                upc_or_plu=upc,
                                in_stock=avail not in {"OUT_OF_STOCK", "NOT_AVAILABLE"},
                            )
                        )
                except (ValueError, TypeError):
                    continue

        return candidates

    def _parse_next_data(self, html: str) -> List[RawCandidate]:
        soup = BeautifulSoup(html, "html.parser")
        script_tag = soup.find("script", id="__NEXT_DATA__")
        if not script_tag or not script_tag.string:
            return []
        try:
            return self._extract_from_search_json(json.loads(script_tag.string))
        except json.JSONDecodeError:
            return []