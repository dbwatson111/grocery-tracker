import re
from typing import Any, Dict, List
from bs4 import BeautifulSoup
from .base import RawCandidate


class PuebloScraper:
    def __init__(self, store_cfg: Dict[str, Any]):
        self.store_id = store_cfg["id"]
        self.scraper_cfg = store_cfg["scraper"]
        self.base_url = self.scraper_cfg["base_url"].rstrip("/")
        self.store_label = self.scraper_cfg["store_label"]

    def search(self, query: str) -> List[RawCandidate]:
        return self.search_many([query]).get(query, [])

    def search_many(self, queries: List[str]) -> Dict[str, List[RawCandidate]]:
        results_map: Dict[str, List[RawCandidate]] = {q: [] for q in queries}
        if not queries:
            return results_map

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            print("[Pueblo] Playwright not installed.")
            return results_map

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": 1366, "height": 900},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            page = context.new_page()

            intercepted_json: List[Any] = []

            def handle_response(response):
                try:
                    ct = response.headers.get("content-type", "")
                    if "application/json" in ct and response.status == 200:
                        intercepted_json.append(response.json())
                except Exception:
                    pass

            page.on("response", handle_response)

            try:
                page.goto(self.base_url, wait_until="domcontentloaded", timeout=35000)
                page.wait_for_timeout(2000)

                # Select the specific Aguadilla store if a store selector dropdown/modal is visible
                try:
                    branch = page.locator(f"text=/{re.escape(self.store_label)}/i").first
                    if branch.is_visible(timeout=2000):
                        branch.click()
                        page.wait_for_timeout(1500)
                except Exception:
                    pass

                page.evaluate("window.scrollTo(0, 0)")
                page.wait_for_timeout(500)

                search_input = self._find_header_search_input(page)

                for q in queries:
                    intercepted_json.clear()
                    try:
                        if search_input:
                            page.evaluate("window.scrollTo(0, 0)")
                            search_input.click()
                            search_input.fill("")
                            search_input.fill(q)
                            search_input.press("Enter")
                            page.wait_for_timeout(2500)
                        else:
                            # Direct URL fallback if header search bar is dynamically obscured
                            page.goto(f"{self.base_url}/?s={q}", wait_until="domcontentloaded", timeout=20000)
                            page.wait_for_timeout(2000)

                        cands = self._extract_from_json_payloads(intercepted_json)
                        if not cands:
                            cands = self._parse_pueblo_cards(page.content())

                        results_map[q] = cands
                        print(f"[Pueblo:{self.store_label}] '{q}' -> {len(cands)} candidates")
                    except Exception as q_exc:
                        print(f"[Pueblo:{self.store_label}] Query '{q}' failed: {q_exc}")

            except Exception as exc:
                print(f"[Pueblo:{self.store_label}] Session failed: {exc}")
            finally:
                browser.close()

        return results_map

    def _find_header_search_input(self, page):
        """Finds any visible input near the top header (y < 250px), clicking a search icon first if needed."""
        def scan_top_inputs():
            inputs = page.locator("input:not([type='hidden']):not([type='checkbox']):not([type='radio'])")
            count = inputs.count()
            for i in range(count):
                loc = inputs.nth(i)
                try:
                    if loc.is_visible(timeout=300):
                        box = loc.bounding_box()
                        # Ignore quantity '0' inputs inside product cards (which have small width ~40-60px)
                        if box and box["y"] < 250 and box["width"] > 100:
                            return loc
                except Exception:
                    continue
            return None

        found = scan_top_inputs()
        if found:
            return found

        # Try clicking a magnifying glass / search toggle icon in the header
        for toggle_sel in [
            "header button:has(svg)",
            "nav button:has(svg)",
            "[aria-label*='search' i]",
            "[aria-label*='buscar' i]",
            ".search-icon, .icon-search, [class*='search' i]",
        ]:
            try:
                btn = page.locator(toggle_sel).first
                if btn.is_visible(timeout=500):
                    box = btn.bounding_box()
                    if box and box["y"] < 200:
                        btn.click()
                        page.wait_for_timeout(600)
                        found = scan_top_inputs()
                        if found:
                            return found
            except Exception:
                continue

        return None

    def _extract_from_json_payloads(self, payloads: List[Any]) -> List[RawCandidate]:
        candidates: List[RawCandidate] = []
        seen = set()

        def walk(node: Any):
            if isinstance(node, list):
                for item in node:
                    walk(item)
            elif isinstance(node, dict):
                name = node.get("name") or node.get("title") or node.get("productName") or node.get("description")
                raw_price = node.get("price") or node.get("regularPrice") or node.get("unitPrice")
                if name and raw_price is not None:
                    try:
                        price_val = float(str(raw_price).replace("$", "").strip())
                        if price_val > 0 and str(name) not in seen:
                            seen.add(str(name))
                            sale_raw = node.get("salePrice") or node.get("promoPrice") or node.get("specialPrice")
                            sale_val = float(str(sale_raw).replace("$", "").strip()) if sale_raw else None
                            upc = str(node.get("upc") or node.get("sku") or node.get("barcode") or node.get("id") or "")
                            candidates.append(
                                RawCandidate(
                                    store_id=self.store_id,
                                    product_id=upc or f"pueblo_{abs(hash(name)) % 10**8}",
                                    name=str(name).strip(),
                                    price=price_val,
                                    sale_price=sale_val if (sale_val and sale_val < price_val) else None,
                                    upc_or_plu=upc,
                                    in_stock=bool(node.get("inStock", True)),
                                )
                            )
                    except (ValueError, TypeError):
                        pass
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        walk(v)

        for p in payloads:
            walk(p)
        return candidates

    def _parse_pueblo_cards(self, html: str) -> List[RawCandidate]:
        soup = BeautifulSoup(html, "html.parser")
        candidates: List[RawCandidate] = []
        seen_names = set()
        price_pattern = re.compile(r"\$\s*(\d+\.\d{2})")

        ui_noise_phrases = (
            "recogido:",
            "seleccionar fecha",
            "iniciar sesión",
            "iniciar sesion",
            "añadir al carrito",
            "mi carrito",
            "ver carrito",
            "pasillo virtual",
            "pueblo points",
        )

        for card in soup.find_all(["div", "article", "li"]):
            # Skip site header, navigation bar, and footer containers
            if card.find_parent(["header", "nav", "footer"]):
                continue

            # Skip grid/row wrappers that contain more than 1 product quantity input
            if len(card.find_all("input")) > 1:
                continue

            lines = [ln.strip() for ln in card.get_text("\n", strip=True).split("\n") if ln.strip()]
            if len(lines) < 3 or len(lines) > 8:
                continue

            joined = " ".join(lines)
            lower_joined = joined.lower()

            # Reject header/pickup/login chrome
            if any(noise in lower_joined for noise in ui_noise_phrases):
                continue

            prices = price_pattern.findall(joined)
            if not prices or len(prices) > 2:
                continue

            non_price_lines = [
                ln for ln in lines
                if not price_pattern.search(ln) and ln not in {"0", "+", "-", "LB"}
            ]
            clean_name = " ".join(non_price_lines).strip()
            if len(clean_name) < 4 or clean_name.lower() in seen_names:
                continue
            seen_names.add(clean_name.lower())

            numeric_prices = [float(p) for p in prices]
            reg_price = max(numeric_prices)
            sale_price = min(numeric_prices) if len(numeric_prices) == 2 and min(numeric_prices) < reg_price else None

            # Ignore $0.00 empty mini-cart subtotals
            if reg_price <= 0:
                continue

            candidates.append(
                RawCandidate(
                    store_id=self.store_id,
                    product_id=f"pueblo_{abs(hash(clean_name)) % 10**8}",
                    name=clean_name,
                    price=reg_price,
                    sale_price=sale_price,
                    in_stock=True,
                )
            )

        return candidates