from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from typing import Any, Dict, List, Optional
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from scrapers.base import (
    RawCandidate,
    infer_base_quantity,
    match_candidate,
    normalize_text,
    normalize_upc,
    title_fingerprint,
)
from scrapers.freshmart import FreshMartScraper
from scrapers.pueblo import PuebloScraper
from scrapers.walmart import WalmartScraper

BASE_DIR = Path(__file__).resolve().parent
STORES_FILE = BASE_DIR / "stores.json"
LIST_FILE = BASE_DIR / "shopping_list.json"

app = FastAPI(title="Aguadilla & Isabela Grocery Price Tracker")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


def read_json(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, data: Dict[str, Any]) -> None:
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def build_scraper(store_cfg: Dict[str, Any]):
    scraper_meta = store_cfg.get("scraper")
    if not scraper_meta:
        return None
    stype = scraper_meta.get("type")
    if stype == "freshmart_noq":
        return FreshMartScraper(store_cfg)
    if stype == "pueblo_web":
        return PuebloScraper(store_cfg)
    if stype == "walmart_web":
        return WalmartScraper(store_cfg)
    return None


@app.get("/")
def serve_ui():
    return FileResponse(
        BASE_DIR / "static" / "index.html",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.get("/api/state")
def get_state():
    return {
        "stores": read_json(STORES_FILE).get("stores", []),
        "items": read_json(LIST_FILE).get("items", []),
    }


@app.post("/api/sync")
def sync_all_stores():
    stores = read_json(STORES_FILE).get("stores", [])
    list_doc = read_json(LIST_FILE)
    items = list_doc.get("items", [])

    # Collect per-store search queries (using store-specific searchText if configured)
    queries_by_store: Dict[str, List[str]] = {s["id"]: [] for s in stores}
    for item in items:
        specs = item.get("store_specs", {})
        for store in stores:
            sid = store["id"]
            spec = specs.get(sid, {})
            q = (spec.get("searchText") or item.get("searchText") or item["display_name"]).strip().lower()
            if q and q not in queries_by_store[sid]:
                queries_by_store[sid].append(q)

    raw_results: Dict[str, Dict[str, List[RawCandidate]]] = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {}
        for store in stores:
            scraper = build_scraper(store)
            if scraper and queries_by_store[store["id"]]:
                futures[pool.submit(scraper.search_many, queries_by_store[store["id"]])] = store["id"]
        for fut, sid in futures.items():
            raw_results[sid] = fut.result()

    matched_count = 0
    for item in items:
        item.setdefault("prices", {})
        specs = item.get("store_specs", {})

        for sid, query_map in raw_results.items():
            spec = specs.get(sid, {})
            q = (spec.get("searchText") or item.get("searchText") or item["display_name"]).strip().lower()
            candidates = query_map.get(q, [])

            # Build matcher config using store-specific brand spec when present, else item-level fallback
            matcher_cfg = {
                "preferred_id": spec.get("preferred_id") or item.get("preferred_id"),
                "upc_or_plu": spec.get("upc_or_plu") or item.get("upc_or_plu", ""),
                "match_name_contains": spec.get("match_name_contains") or item.get("match_name_contains", []),
                "exclude_name_contains": spec.get("exclude_name_contains") or item.get("exclude_name_contains", []),
            }

            hit = match_candidate(matcher_cfg, candidates)
            if hit:
                cand, matched_by = hit
                qty = spec.get("base_qty") or item.get("default_base_qty") or item.get("target_base_qty") or 16.0
                unit = spec.get("base_unit") or item.get("default_base_unit") or item.get("target_base_unit") or "oz"
                brand_label = spec.get("brand_name") or cand.name

                item["prices"][sid] = {
                    "price": cand.price,
                    "salePrice": cand.sale_price,
                    "inStock": cand.in_stock,
                    "matchedBy": matched_by,
                    "matchedName": cand.name,
                    "brand_name": brand_label,
                    "base_qty": qty,
                    "base_unit": unit,
                }
                matched_count += 1

    write_json(LIST_FILE, list_doc)
    return {"status": "ok", "matched_entries": matched_count, "items": items}


@app.get("/api/search")
def search_across_stores(q: str):
    query = q.strip()
    if not query:
        return {"candidates": []}

    stores = read_json(STORES_FILE).get("stores", [])
    active_scrapers = [(s["id"], build_scraper(s)) for s in stores]
    active_scrapers = [(sid, scr) for sid, scr in active_scrapers if scr is not None]

    raw_by_store: Dict[str, List[RawCandidate]] = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {pool.submit(scr.search, query): sid for sid, scr in active_scrapers}
        for fut, sid in futures.items():
            raw_by_store[sid] = fut.result()[:15]

    grouped: Dict[str, Dict[str, Any]] = {}
    upc_to_group: Dict[str, str] = {}

    for sid, cands in raw_by_store.items():
        for c in cands:
            upc_key = normalize_upc(c.upc_or_plu)
            fp_key = f"fp_{title_fingerprint(c.name)}"

            if upc_key and upc_key in upc_to_group:
                group_key = upc_to_group[upc_key]
            else:
                group_key = fp_key
                if upc_key:
                    upc_to_group[upc_key] = group_key

            qty, unit = infer_base_quantity(c.name)
            if group_key not in grouped:
                grouped[group_key] = {
                    "name": c.name,
                    "searchText": query.lower(),
                    "upc_or_plu": c.upc_or_plu,
                    "target_base_qty": qty,
                    "target_base_unit": unit,
                    "prices": {},
                }
            elif not grouped[group_key]["upc_or_plu"] and c.upc_or_plu:
                grouped[group_key]["upc_or_plu"] = c.upc_or_plu

            grouped[group_key]["prices"][sid] = {
                "price": c.price,
                "salePrice": c.sale_price,
                "inStock": c.in_stock,
                "matchedBy": "live_search",
                "matchedName": c.name,
                "brand_name": c.name,
                "product_id": c.product_id,
                "upc_or_plu": c.upc_or_plu,
                "base_qty": qty,
                "base_unit": unit,
            }

    return {"candidates": list(grouped.values())}


class StoreSpecPayload(BaseModel):
    brand_name: str
    searchText: str
    preferred_id: Optional[str] = None
    upc_or_plu: str = ""
    base_qty: float
    base_unit: str
    price: Optional[float] = None


class UpsertItemPayload(BaseModel):
    existing_item_key: Optional[str] = None
    display_name: str
    parent_category: Optional[str] = None
    searchText: str
    default_base_qty: float = 16.0
    default_base_unit: str = "oz"
    in_basket: bool = True
    store_specs: Dict[str, StoreSpecPayload] = {}


def _extract_keywords(brand_name: str) -> List[str]:
    seen = []
    stop = {"from", "the", "and", "with", "of", "in", "by", "454g"}
    for tok in normalize_text(brand_name).split():
        if len(tok) > 1 and tok not in stop and tok not in seen:
            seen.append(tok)
    return seen[:4]


@app.post("/api/items")
def upsert_item(payload: UpsertItemPayload):
    list_doc = read_json(LIST_FILE)
    items = list_doc.get("items", [])

    target_item = None
    if payload.existing_item_key:
        for it in items:
            if it["item_key"] == payload.existing_item_key:
                target_item = it
                break

    clean_parent = (payload.parent_category or "").strip() or None
                    
    if target_item is None:
        slug = "".join(ch if ch.isalnum() else "_" for ch in payload.display_name.lower()).strip("_")
        target_item = {
            "item_key": f"{slug}_{len(items) + 1}",
            "display_name": payload.display_name,
            "parent_category": clean_parent,
            "searchText": payload.searchText.strip().lower(),
            "unit_type": "volume" if payload.default_base_unit == "fl_oz" else "weight",
            "default_base_qty": payload.default_base_qty,
            "default_base_unit": payload.default_base_unit,
            "in_basket": payload.in_basket,
            "store_specs": {},
            "prices": {},
        }
        items.append(target_item)
    else:
        target_item["display_name"] = payload.display_name
        target_item["parent_category"] = clean_parent
        target_item["in_basket"] = payload.in_basket

    # Rebuild store_specs from submitted form so cleared/unlinked stores are removed cleanly
    old_prices = target_item.get("prices", {})
    new_specs: Dict[str, Any] = {}
    new_prices: Dict[str, Any] = {}

    for sid, spec in payload.store_specs.items():
        clean_brand = spec.brand_name.strip()
        if not clean_brand and not spec.price:
            continue

        new_specs[sid] = {
            "brand_name": clean_brand or payload.display_name,
            "searchText": (spec.searchText or payload.searchText).strip().lower(),
            "preferred_id": spec.preferred_id,
            "upc_or_plu": spec.upc_or_plu.strip(),
            "match_name_contains": _extract_keywords(clean_brand or payload.display_name),
            "base_qty": spec.base_qty,
            "base_unit": spec.base_unit,
        }

        if spec.price is not None and spec.price > 0:
            new_prices[sid] = {
                "price": spec.price,
                "salePrice": old_prices.get(sid, {}).get("salePrice"),
                "inStock": True,
                "matchedBy": old_prices.get(sid, {}).get("matchedBy", "confirmed_search"),
                "matchedName": clean_brand,
                "brand_name": clean_brand,
                "base_qty": spec.base_qty,
                "base_unit": spec.base_unit,
            }
        elif sid in old_prices:
            new_prices[sid] = old_prices[sid]

    target_item["store_specs"] = new_specs
    target_item["prices"] = new_prices

    write_json(LIST_FILE, list_doc)
    return {"status": "ok", "item": target_item, "items": items}


class BasketTogglePayload(BaseModel):
    in_basket: bool


@app.patch("/api/items/{item_key}/basket")
def toggle_item_basket(item_key: str, payload: BasketTogglePayload):
    list_doc = read_json(LIST_FILE)
    for item in list_doc.get("items", []):
        if item["item_key"] == item_key:
            item["in_basket"] = payload.in_basket
            write_json(LIST_FILE, list_doc)
            return {"status": "ok", "items": list_doc["items"]}
    raise HTTPException(status_code=404, detail="Item not found")


@app.post("/api/basket/all")
def set_all_basket(payload: BasketTogglePayload):
    list_doc = read_json(LIST_FILE)
    for item in list_doc.get("items", []):
        item["in_basket"] = payload.in_basket
    write_json(LIST_FILE, list_doc)
    return {"status": "ok", "items": list_doc["items"]}

class CategoryBasketPayload(BaseModel):
    parent_category: str
    in_basket: bool

@app.post("/api/basket/category")
def set_category_basket(payload: CategoryBasketPayload):
    list_doc = read_json(LIST_FILE)
    target = payload.parent_category.strip().lower()
    for item in list_doc.get("items", []):
        if (item.get("parent_category") or "").strip().lower() == target:
            item["in_basket"] = payload.in_basket
    write_json(LIST_FILE, list_doc)
    return {"status": "ok", "items": list_doc["items"]}

@app.delete("/api/items/{item_key}")
def delete_item(item_key: str):
    list_doc = read_json(LIST_FILE)
    before = len(list_doc.get("items", []))
    list_doc["items"] = [i for i in list_doc.get("items", []) if i["item_key"] != item_key]
    if len(list_doc["items"]) == before:
        raise HTTPException(status_code=404, detail="Item not found")
    write_json(LIST_FILE, list_doc)
    return {"status": "ok", "items": list_doc["items"]}