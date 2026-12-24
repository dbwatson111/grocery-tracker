import re
from typing import Any, Dict, List
from bs4 import BeautifulSoup
from .base import RawCandidate


class PuebloScraper:
    def __init__(self, store_cfg: Dict[str, Any]):
        self.store_id = store_cfg["id"]
        self.scraper_cfg = store_cfg["scraper"]
        self.base_url = self.scraper_cfg.get("base_url", "https://www.puebloweb.com").rstrip("/")
        self.store_label = self.scraper_cfg.get("store_label", "Aguadilla")

    def search(self, query: str) -> List[RawCandidate]:
        return self.search_many([query]).get(query, [])

    def _dismiss_overlays(self, page) -> None:
        """Closes Pueblo's full-screen Alpine.js location/promo modal if present."""
        close_selectors = [
            "button:has-text('Continuar')",
            "button:has-text('Confirmar')",
            "button:has-text('Cerrar')",
            "button:has-text('Aceptar')",
            "button[aria-label='Close']",
            "[x-on\\:click*='open = false']",
            "[x-on\\:click*='show = false']",
        ]
        for sel in close_selectors:
            try:
                btn = page.locator(sel).first
                if btn.is_visible(timeout=400):
                    btn.click(timeout=1500)
                    page.wait_for_timeout(500)
                    return
            except Exception:
                continue

        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(400)
        except Exception:
            pass

    def _select_aguadilla_branch(self, page) -> None:
        """Selects an Aguadilla branch in Pueblo's store picker modal if shown."""
        try:
            aguadilla_opt = page.locator(f"text=/{self.store_label}/i").first
            if aguadilla_opt.is_visible(timeout=1200):
                aguadilla_opt.click(timeout=1500)
                page.wait_for_timeout(600)
        except Exception:
            pass
        self._dismiss_overlays(page)

    def _extract_prices(self, text: str) -> List[float]:
        """
        Extracts per-item prices from Pueblo card text, handling multi-buy promos like:
        '2/$5', '2/$5.00', '2 / $5.00', '3 for $10', '2 por $5.00', '2 x $5.00'.
        """
        prices: List[float] = []

        # 1. Multi-buy promo pattern: qty + separator (/, for, por, x) + $amount (optional cents)
        multibuy_re = re.compile(
            r"\b(\d+)\s*(?:/|for|por|x)\s*\$\s*(\d+(?:\.\d{1,2})?)\b",
            re.IGNORECASE,
        )
        # Keep track of matched spans so we don't double-count the same "$5.00" as a regular price
        consumed_spans: List[tuple[int, int]] = []

        for m in multibuy_re.finditer(text):
            qty = int(m.group(1))
            total = float(m.group(2))
            if qty >= 2 and total > 0:
                per_item = round(total / qty, 2)
                prices.append(per_item)
                consumed_spans.append(m.span())

        # 2. Standard single-item prices (outside any already-matched multi-buy span)
        single_re = re.compile(r"\$\s*(\d+\.\d{2})")
        for m in single_re.finditer(text):
            start, end = m.span()
            if any(cs <= start and end <= ce for cs, ce in consumed_spans):
                continue
            val = float(m.group(1))
            if val > 0:
                prices.append(val)

        return prices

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
                locale="es-PR",
            )
            page = context.new_page()

            try:
                page.goto(self.base_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1500)
                self._select_aguadilla_branch(page)

                for q in queries:
                    try:
                        self._dismiss_overlays(page)
                        search_input = page.locator("input[name='q']").first

                        if search_input.is_visible(timeout=2500):
                            try:
                                search_input.click(timeout=3000)
                            except Exception:
                                # Fallback if a transparent backdrop still intercepts pointer events
                                search_input.click(force=True)
                            search_input.fill("")
                            search_input.type(q, delay=50)
                            search_input.press("Enter")
                        else:
                            page.goto(
                                f"{self.base_url}/search?q={q.replace(' ', '+')}",
                                wait_until="domcontentloaded",
                                timeout=25000,
                            )

                        page.wait_for_timeout(2500)
                        html = page.content()
                        cands = self._parse_pueblo_cards(html)
                        results_map[q] = cands
                        print(f"[Pueblo:{self.store_label}] '{q}' -> {len(cands)} candidates")
                    except Exception as q_exc:
                        print(f"[Pueblo:{self.store_label}] Query '{q}' failed: {q_exc}")
            except Exception as exc:
                print(f"[Pueblo:{self.store_label}] Session failed: {exc}")
            finally:
                try:
                    context.close()
                    browser.close()
                except Exception:
                    pass

        return results_map

    def _parse_pueblo_cards(self, html: str) -> List[RawCandidate]:
        soup = BeautifulSoup(html, "html.parser")
        candidates: List[RawCandidate] = []
        seen_names = set()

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

            numeric_prices = self._extract_prices(joined)
            if not numeric_prices or len(numeric_prices) > 2:
                continue

            non_price_lines = [
                ln for ln in lines
                if "$" not in ln and ln not in {"0", "+", "-", "LB"}
            ]
            clean_name = " ".join(non_price_lines).strip()
            if len(clean_name) < 4 or clean_name.lower() in seen_names:
                continue
            seen_names.add(clean_name.lower())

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