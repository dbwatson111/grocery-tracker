from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Dict, List, Optional
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from scrapers.base import (
    RawCandidate,
    infer_base_quantity,
    match_candidate,
    normalize_upc,
)
from scrapers.freshmart import FreshMartScraper
from scrapers.pueblo import PuebloScraper

BASE_DIR = Path(__file__).parent
STORES_FILE = BASE_DIR / "stores.json"
LIST_FILE = BASE_DIR / "shopping_list.json"

app = FastAPI(title="Aguadilla & Isabela Grocery Tracker")


def read_json(path: Path) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, data: Dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8") as f:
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
    return None


@app.get("/")
def serve_ui():
    return FileResponse(BASE_DIR / "static" / "index.html")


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

    # Deduplicate search queries across items
    unique_queries = sorted(
        {item["searchText"] for item in items if item.get("searchText")}
    )
    active_scrapers = [(s["id"], build_scraper(s)) for s in stores]
    active_scrapers = [(sid, scr) for sid, scr in active_scrapers if scr is not None]

    # Cache: (store_id, query) -> List[RawCandidate]
    search_cache: Dict[tuple[str, str], List[RawCandidate]] = {}

    def fetch_store_queries(store_id: str, scraper: Any, queries: List[str]):
        if hasattr(scraper, "search_many"):
            return store_id, scraper.search_many(queries)
        return store_id, {q: scraper.search(q) for q in queries}

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(fetch_store_queries, sid, scr, unique_queries)
            for sid, scr in active_scrapers
        ]
        for fut in futures:
            sid, query_map = fut.result()
            for q, results in query_map.items():
                search_cache[(sid, q)] = results

    now_iso = datetime.now(timezone.utc).isoformat()
    matched_count = 0

    for item in items:
        q = item["searchText"]
        item.setdefault("prices", {})

        for sid, _ in active_scrapers:
            candidates = search_cache.get((sid, q), [])
            match = match_candidate(item, candidates)
            if match:
                cand, method = match
                item["prices"][sid] = {
                    "price": cand.price,
                    "salePrice": cand.sale_price,
                    "inStock": cand.in_stock,
                    "matchedBy": method,
                    "matchedName": cand.name,
                    "updatedAt": now_iso,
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
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(scr.search, query): sid for sid, scr in active_scrapers}
        for fut, sid in futures.items():
            raw_by_store[sid] = fut.result()[:12]

    # Group matching candidates across stores by normalized UPC or normalized title
    grouped: Dict[str, Dict[str, Any]] = {}
    for sid, cands in raw_by_store.items():
        for c in cands:
            upc_key = normalize_upc(c.upc_or_plu)
            group_key = f"upc_{upc_key}" if upc_key else f"name_{c.name.lower()[:32]}"

            if group_key not in grouped:
                qty, unit = infer_base_quantity(c.name)
                grouped[group_key] = {
                    "name": c.name,
                    "searchText": query.lower(),
                    "upc_or_plu": c.upc_or_plu,
                    "target_base_qty": qty,
                    "target_base_unit": unit,
                    "prices": {},
                }

            grouped[group_key]["prices"][sid] = {
                "price": c.price,
                "salePrice": c.sale_price,
                "inStock": c.in_stock,
                "matchedBy": "live_search",
                "matchedName": c.name,
            }

    return {"candidates": list(grouped.values())}


class NewItemPayload(BaseModel):
    display_name: str
    searchText: str
    upc_or_plu: str = ""
    target_base_qty: float
    target_base_unit: str
    in_basket: bool = True
    prices: Dict[str, Any] = {}


@app.post("/api/items")
def add_item(payload: NewItemPayload):
    list_doc = read_json(LIST_FILE)
    items = list_doc.get("items", [])

    slug = "".join(
        ch if ch.isalnum() else "_" for ch in payload.display_name.lower()
    ).strip("_")
    item_key = f"{slug}_{len(items) + 1}"

    new_entry = {
        "item_key": item_key,
        "display_name": payload.display_name,
        "searchText": payload.searchText,
        "preferred_id": None,
        "upc_or_plu": payload.upc_or_plu,
        "match_name_contains": payload.display_name.lower().split()[:3],
        "unit_type": "volume" if payload.target_base_unit == "fl_oz" else "weight",
        "target_base_qty": payload.target_base_qty,
        "target_base_unit": payload.target_base_unit,
        "in_basket": payload.in_basket,
        "prices": payload.prices,
    }
    items.append(new_entry)
    write_json(LIST_FILE, list_doc)
    return {"status": "ok", "item": new_entry, "items": items}


class BasketTogglePayload(BaseModel):
    in_basket: bool


@app.patch("/api/items/{item_key}/basket")
def toggle_basket(item_key: str, payload: BasketTogglePayload):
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


@app.delete("/api/items/{item_key}")
def delete_item(item_key: str):
    list_doc = read_json(LIST_FILE)
    list_doc["items"] = [
        i for i in list_doc.get("items", []) if i["item_key"] != item_key
    ]
    write_json(LIST_FILE, list_doc)
    return {"status": "ok", "items": list_doc["items"]}
