"""3-tier food nutrition lookup & personal cache manager.

Tier 1: data/my_foods.csv (personal staples, supplements, nutrition labels, cached chains)
Tier 2: .agents/skills/diet-logger/data/china_food_db.csv (China Food Composition Table 6th ed.)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from difflib import SequenceMatcher
from typing import Any

from common import (
    CFCD_DB_PATH,
    MY_FOODS_HEADERS,
    MY_FOODS_PATH,
    read_csv_rows,
    write_csv_rows,
)

# Common Chinese meal shorthand aliases -> preferred canonical search terms
QUERY_SYNONYMS: dict[str, list[str]] = {
    "米饭": ["粳米饭（蒸）", "籼米饭（蒸）", "米饭"],
    "熟米饭": ["粳米饭（蒸）", "籼米饭（蒸）", "米饭"],
    "白米饭": ["粳米饭（蒸）", "籼米饭（蒸）", "米饭"],
    "大米饭": ["粳米饭（蒸）", "籼米饭（蒸）", "米饭"],
    "鸡胸肉": ["鸡胸脯肉", "鸡胸肉"],
    "鸡腿肉": ["鸡腿", "鸡腿肉"],
    "鸡蛋": ["鸡蛋（代表值）", "鸡蛋（红皮）", "鸡蛋（白皮）", "煮鸡蛋"],
    "植物油": ["花生油", "菜籽油", "大豆油", "调和油"],
    "炒菜油": ["花生油", "菜籽油", "大豆油"],
    "食用油": ["花生油", "菜籽油", "大豆油"],
    "猪瘦肉": ["猪肉（瘦）", "猪里脊"],
    "猪肉": ["猪肉（瘦）", "猪肉（代表值）", "猪肉（肥瘦）"],
    "牛肉": ["牛肉（瘦）", "牛肉（代表值）", "牛腱子"],
    "全麦面包": ["面包（全麦）", "全麦面包", "面包"],
}


def _to_float(val: str | None) -> float:
    if not val:
        return 0.0
    try:
        return round(float(val), 2)
    except ValueError:
        return 0.0


def _score_match(query: str, name: str, aliases: str = "") -> float:
    q = query.strip().lower()
    n = name.strip().lower()
    core_n = re.sub(r"[（(].*?[）)]", "", n).strip()
    alias_list = [a.strip().lower() for a in aliases.split("|") if a.strip()]

    if q == n or q in alias_list:
        return 1.0
    if q == core_n:
        if "代表值" in n or "均值" in n or "蒸" in n or "瘦" in n:
            return 0.97
        return 0.94
    if any(q in a or a in q for a in alias_list):
        return 0.92
    if q in n:
        return 0.85 - min(0.15, (len(n) - len(q)) * 0.015)
    if n in q:
        return 0.75
    return SequenceMatcher(None, q, n).ratio() * 0.72


def search_food(query: str, limit: int = 5) -> dict[str, Any]:
    terms = [query] + QUERY_SYNONYMS.get(query.strip(), [])

    # Tier 1: Personal food library
    tier1_hits: list[tuple[float, dict[str, Any]]] = []
    for row in read_csv_rows(MY_FOODS_PATH):
        name = row.get("name", "")
        aliases = row.get("aliases", "")
        best = max(_score_match(t, name, aliases) for t in terms)
        if best >= 0.45:
            tier1_hits.append(
                (
                    best,
                    {
                        "tier": "tier1_personal",
                        "score": round(best, 3),
                        "name": name,
                        "default_serving_g": _to_float(row.get("default_serving_g")),
                        "kcal_100g": _to_float(row.get("calories_kcal")),
                        "protein_100g": _to_float(row.get("protein_g")),
                        "fat_100g": _to_float(row.get("fat_g")),
                        "carbs_100g": _to_float(row.get("carbs_g")),
                        "fiber_100g": _to_float(row.get("fiber_g")),
                        "source": row.get("source", "personal"),
                        "notes": row.get("notes", ""),
                    },
                )
            )
    tier1_hits.sort(key=lambda x: x[0], reverse=True)

    # Tier 2: China Food Composition Table (6th ed.)
    tier2_hits: list[tuple[float, dict[str, Any]]] = []
    for row in read_csv_rows(CFCD_DB_PATH):
        name = row.get("name", "")
        best = max(_score_match(t, name) for t in terms)
        if best >= 0.45:
            tier2_hits.append(
                (
                    best,
                    {
                        "tier": "tier2_cfcd",
                        "score": round(best, 3),
                        "food_code": row.get("food_code", ""),
                        "name": name,
                        "category": row.get("category", ""),
                        "state_hint": row.get("state_hint", "通用"),
                        "kcal_100g": _to_float(row.get("calories_kcal")),
                        "protein_100g": _to_float(row.get("protein_g")),
                        "fat_100g": _to_float(row.get("fat_g")),
                        "carbs_100g": _to_float(row.get("carbs_g")),
                        "fiber_100g": _to_float(row.get("fiber_g")),
                    },
                )
            )
    tier2_hits.sort(key=lambda x: x[0], reverse=True)

    return {
        "query": query,
        "tier1_personal": [item for _, item in tier1_hits[:limit]],
        "tier2_cfcd": [item for _, item in tier2_hits[:limit]],
        "hint": (
            "命中一级个人库"
            if tier1_hits and tier1_hits[0][0] >= 0.75
            else (
                "命中二级《中国食物成分表》官方库，注意核对 state_hint 生/熟状态"
                if tier2_hits and tier2_hits[0][0] >= 0.6
                else "一二级未精准命中，若为连锁品牌/包装食品请走三级联网查官方营养表并用 --add-personal 缓存"
            )
        ),
    }


def add_personal_food(args: argparse.Namespace) -> dict[str, Any]:
    rows = read_csv_rows(MY_FOODS_PATH)
    new_row = {
        "name": args.name.strip(),
        "aliases": args.aliases.strip(),
        "default_serving_g": str(args.default_serving) if args.default_serving is not None else "",
        "calories_kcal": f"{args.kcal:.1f}",
        "protein_g": f"{args.protein:.1f}",
        "fat_g": f"{args.fat:.1f}",
        "carbs_g": f"{args.carbs:.1f}",
        "fiber_g": f"{args.fiber:.1f}",
        "source": args.source.strip(),
        "notes": args.notes.strip(),
    }

    updated = False
    for i, r in enumerate(rows):
        if r.get("name", "").strip().lower() == new_row["name"].lower():
            rows[i] = new_row
            updated = True
            break
    if not updated:
        rows.append(new_row)

    write_csv_rows(MY_FOODS_PATH, MY_FOODS_HEADERS, rows)
    return {"ok": True, "action": "updated" if updated else "inserted", "food": new_row}


def main() -> None:
    parser = argparse.ArgumentParser(description="食物营养三级查表与个人库管理")
    parser.add_argument("queries", nargs="*", help="待查询的食物名称（可一次传多个）")
    parser.add_argument("--limit", type=int, default=5, help="每级最多返回条数")
    parser.add_argument("--add-personal", action="store_true", help="添加或更新个人常用食物库")
    parser.add_argument("--name", default="", help="食物名称")
    parser.add_argument("--aliases", default="", help="别名，用 | 分隔")
    parser.add_argument("--default-serving", type=float, default=None, help="默认一份克重 (g)")
    parser.add_argument("--kcal", type=float, default=0.0, help="每100g热量 (kcal)")
    parser.add_argument("--protein", type=float, default=0.0, help="每100g蛋白质 (g)")
    parser.add_argument("--fat", type=float, default=0.0, help="每100g脂肪 (g)")
    parser.add_argument("--carbs", type=float, default=0.0, help="每100g碳水 (g)")
    parser.add_argument("--fiber", type=float, default=0.0, help="每100g膳食纤维 (g)")
    parser.add_argument("--source", default="personal", help="数据来源 (label_photo/web_official/personal)")
    parser.add_argument("--notes", default="", help="备注")
    args = parser.parse_args()

    if args.add_personal:
        if not args.name.strip():
            print(json.dumps({"ok": False, "error": "--add-personal 需要提供 --name"}, ensure_ascii=False), file=sys.stderr)
            sys.exit(1)
        print(json.dumps(add_personal_food(args), ensure_ascii=False, indent=2))
        return

    if not args.queries:
        parser.print_help()
        sys.exit(1)

    results = [search_food(q, limit=args.limit) for q in args.queries]
    print(json.dumps({"ok": True, "results": results}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
