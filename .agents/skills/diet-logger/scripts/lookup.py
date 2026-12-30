"""3-tier food nutrition lookup & personal cache manager.

Tier 1: data/my_foods.csv (personal staples, supplements, nutrition labels, cached chains)
Tier 2: .agents/skills/diet-logger/data/china_food_db.csv (China Food Composition Table 6th ed.)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from difflib import SequenceMatcher
from typing import Any

from common import (
    CFCD_DB_PATH,
    MY_FOODS_HEADERS,
    MY_FOODS_PATH,
    SUPPLEMENTS_PATH,
    compact_json,
    load_profile,
    meal_file_for_date,
    now_beijing,
    read_csv_rows,
    sanitize_csv_text,
    valid_number,
    write_csv_rows,
)

# Dual-reviewer audit suffix grammar (must sit at the very end of `notes`):
#   [AGY已核 YYYY-MM-DD | Codex已核 YYYY-MM-DD]
#   [AGY已核 YYYY-MM-DD | Codex未核]
VALID_AUDIT_TAG_RE = re.compile(
    r"(?:^| )\[AGY已核 (\d{4}-\d{2}-\d{2}) \| (?:Codex已核 (\d{4}-\d{2}-\d{2})|Codex未核)\]$"
)
ANY_AUDIT_BRACKET_RE = re.compile(
    r"\[[^\]]*(?:AGY\s*(?:已核|未核)|Codex\s*(?:已核|未核))[^\]]*\]",
    re.IGNORECASE,
)
ANY_AUDIT_TOKEN_RE = re.compile(
    r"(?:AGY\s*(?:已核|未核)|Codex\s*(?:已核|未核))",
    re.IGNORECASE,
)


ISO_DATE_STRICT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
BARE_AUDIT_FRAGMENT_RE = re.compile(
    r"(?:AGY\s*(?:已核|未核)|Codex\s*(?:已核|未核))(?:\s*\d{4}-\d{2}-\d{2}|\s*\d{8})?(?:\s*[|｜]\s*(?:AGY\s*(?:已核|未核)|Codex\s*(?:已核|未核))(?:\s*\d{4}-\d{2}-\d{2}|\s*\d{8})?)?",
    re.IGNORECASE,
)


def _parse_iso_date_not_future(raw: str, ref_today: date) -> tuple[date | None, str | None]:
    if not isinstance(raw, str) or not ISO_DATE_STRICT_RE.fullmatch(raw):
        return None, f"审核标记日期必须为严格 YYYY-MM-DD 格式: {raw!r}"
    try:
        parsed = date.fromisoformat(raw)
    except ValueError:
        return None, f"审核标记包含无效日期: {raw}"
    if parsed > ref_today:
        return None, f"审核标记包含未来日期: {raw}（当前北京时间 {ref_today.isoformat()}）"
    return parsed, None


def strip_audit_tags(notes: str) -> str:
    """Remove any trailing, bracketed, or bare malformed dual-audit tags and normalize spacing."""
    text = sanitize_csv_text(notes)
    cleaned = ANY_AUDIT_BRACKET_RE.sub("", text)
    cleaned = BARE_AUDIT_FRAGMENT_RE.sub("", cleaned)
    cleaned = re.sub(r" {2,}", " ", cleaned).strip()
    return cleaned


def parse_audit_tag(notes: str, *, today: date | None = None) -> dict[str, Any]:
    """Strictly parse the trailing dual-reviewer audit suffix in `notes`."""
    ref_today = today or now_beijing().date()
    raw = "" if notes is None else str(notes)
    match = VALID_AUDIT_TAG_RE.search(raw)
    if match:
        prefix = raw[: match.start()]
        # Enforce at most one half-width space between business notes and tag (no extra trailing spaces)
        if match.group(0).startswith(" ") and (not prefix or prefix.endswith(" ")):
            return {
                "status": "invalid_tag",
                "valid": False,
                "agy_verified": False,
                "codex_verified": False,
                "agy_date": None,
                "codex_date": None,
                "business_notes": strip_audit_tags(raw),
                "raw_tag": match.group(0).lstrip(" "),
                "error": "审核标记与原备注之间的空格格式不规范",
            }
        if ANY_AUDIT_TOKEN_RE.search(prefix):
            return {
                "status": "invalid_tag",
                "valid": False,
                "agy_verified": False,
                "codex_verified": False,
                "agy_date": None,
                "codex_date": None,
                "business_notes": strip_audit_tags(raw),
                "raw_tag": match.group(0).lstrip(" "),
                "error": "发现重复或非末尾的审核标记",
            }
        agy_str = match.group(1)
        codex_str = match.group(2)
        _, agy_err = _parse_iso_date_not_future(agy_str, ref_today)
        if agy_err:
            return {
                "status": "invalid_tag",
                "valid": False,
                "agy_verified": False,
                "codex_verified": False,
                "agy_date": None,
                "codex_date": None,
                "business_notes": prefix,
                "raw_tag": match.group(0).lstrip(" "),
                "error": agy_err,
            }
        if codex_str is not None:
            _, codex_err = _parse_iso_date_not_future(codex_str, ref_today)
            if codex_err:
                return {
                    "status": "invalid_tag",
                    "valid": False,
                    "agy_verified": False,
                    "codex_verified": False,
                    "agy_date": None,
                    "codex_date": None,
                    "business_notes": prefix,
                    "raw_tag": match.group(0).lstrip(" "),
                    "error": codex_err,
                }
            return {
                "status": "both_verified",
                "valid": True,
                "agy_verified": True,
                "codex_verified": True,
                "agy_date": agy_str,
                "codex_date": codex_str,
                "business_notes": prefix,
                "raw_tag": match.group(0).lstrip(" "),
                "error": None,
            }
        return {
            "status": "agy_only",
            "valid": True,
            "agy_verified": True,
            "codex_verified": False,
            "agy_date": agy_str,
            "codex_date": None,
            "business_notes": prefix,
            "raw_tag": match.group(0).lstrip(" "),
            "error": None,
        }

    if ANY_AUDIT_TOKEN_RE.search(raw):
        return {
            "status": "invalid_tag",
            "valid": False,
            "agy_verified": False,
            "codex_verified": False,
            "agy_date": None,
            "codex_date": None,
            "business_notes": strip_audit_tags(raw),
            "raw_tag": "",
            "error": "发现残缺、非末尾或格式非法的审核标记",
        }
    return {
        "status": "unverified",
        "valid": True,
        "agy_verified": False,
        "codex_verified": False,
        "agy_date": None,
        "codex_date": None,
        "business_notes": raw,
        "raw_tag": "",
        "error": None,
    }


def format_notes_with_audit_tag(
    business_notes: str,
    agy_date: str,
    codex_date: str | None = None,
    *,
    today: date | None = None,
) -> str:
    """Attach a canonical dual-reviewer audit suffix to clean business notes."""
    ref_today = today or now_beijing().date()
    agy_parsed, agy_err = _parse_iso_date_not_future(agy_date, ref_today)
    if agy_err or agy_parsed is None:
        raise ValueError(agy_err or "无效 agy_date")
    if codex_date is not None:
        codex_parsed, codex_err = _parse_iso_date_not_future(codex_date, ref_today)
        if codex_err or codex_parsed is None:
            raise ValueError(codex_err or "无效 codex_date")
        tag = f"[AGY已核 {agy_parsed.isoformat()} | Codex已核 {codex_parsed.isoformat()}]"
    else:
        tag = f"[AGY已核 {agy_parsed.isoformat()} | Codex未核]"
    clean_business = strip_audit_tags(business_notes)
    if ANY_AUDIT_TOKEN_RE.search(clean_business):
        raise ValueError("业务备注包含残留审核标记文本，请清理后再打标")
    return f"{clean_business} {tag}" if clean_business else tag


def _substantive_food_key(row: dict[str, str]) -> tuple[Any, ...]:
    """Compare all nutrition/serving/source/business-note fields (excluding aliases & audit tag)."""
    serving_raw = (row.get("default_serving_g") or "").strip()
    serving_val: float | None = round(float(serving_raw), 4) if serving_raw else None
    return (
        serving_val,
        round(float(row.get("calories_kcal") or 0.0), 4),
        round(float(row.get("protein_g") or 0.0), 4),
        round(float(row.get("fat_g") or 0.0), 4),
        round(float(row.get("carbs_g") or 0.0), 4),
        round(float(row.get("fiber_g") or 0.0), 4),
        sanitize_csv_text(row.get("source", "")),
        strip_audit_tags(row.get("notes", "")),
    )

# Common Chinese meal shorthand aliases -> preferred canonical search terms
QUERY_SYNONYMS: dict[str, list[str]] = {
    "香蕉": ["香蕉［甘蕉］"],
    "米饭": ["粳米饭（蒸）", "籼米饭（蒸）", "米饭"],
    "熟米饭": ["粳米饭（蒸）", "籼米饭（蒸）", "米饭"],
    "白米饭": ["粳米饭（蒸）", "籼米饭（蒸）", "米饭"],
    "大米饭": ["粳米饭（蒸）", "籼米饭（蒸）", "米饭"],
    "鸡胸肉": ["鸡胸脯肉", "鸡胸肉"],
    "鸡腿肉": ["鸡腿", "鸡腿肉"],
    "鸡蛋": ["鸡蛋（代表值）", "鸡蛋（红皮）", "鸡蛋（白皮）", "鸡蛋（煮）"],
    "水煮蛋": ["鸡蛋（煮）", "荷包蛋（煮）"],
    "煮鸡蛋": ["鸡蛋（煮）"],
    "煎蛋": ["荷包蛋（油煎）"],
    "煎荷包蛋": ["荷包蛋（油煎）"],
    "荷包蛋": ["荷包蛋（油煎）", "荷包蛋（煮）"],
    "植物油": ["花生油", "菜籽油", "大豆油", "调和油"],
    "炒菜油": ["花生油", "菜籽油", "大豆油"],
    "食用油": ["花生油", "菜籽油", "大豆油"],
    "猪瘦肉": ["猪肉（瘦）", "猪里脊"],
    "猪肉": ["猪肉（瘦）", "猪肉（代表值）", "猪肉（肥瘦）"],
    "猪肥肉": ["猪肥肉（肥，fat89g）"],
    "肥猪肉": ["猪肥肉（肥，fat89g）"],
    "肥肉": ["猪肥肉（肥，fat89g）"],
    "五花肉": ["猪肉（奶脯）［软五花，猪夹心］", "猪肉（奶面）［硬五花］"],
    "牛肉": ["牛肉（代表值，瘦，fat3g）", "牛腱子"],
    "瘦牛肉": ["牛肉（代表值，瘦，fat3g）", "牛肉（里脊肉）［牛柳］"],
    "牛里脊": ["牛肉（里脊肉）［牛柳］"],
    "卤牛腱": ["酱牛肉", "牛腱子（香叶）"],
    "卤牛肉": ["酱牛肉", "牛腱子（香叶）"],
    "牛腱": ["牛肉（小腿肉）［牛展、牛腱子］", "酱牛肉"],
    "烧鸡": ["烤鸡"],
    "青椒": ["辣椒（青、尖）", "甜椒［灯笼椒、柿子椒］"],
    "尖椒": ["辣椒（青、尖）"],
    "柿子椒": ["甜椒［灯笼椒、柿子椒］"],
    "蒜": ["大蒜（白皮，鲜）［蒜头］"],
    "蒜片": ["大蒜（白皮，鲜）［蒜头］"],
    "蒜蓉": ["大蒜（白皮，鲜）［蒜头］"],
    "蒜末": ["大蒜（白皮，鲜）［蒜头］"],
    "小葱": ["葱（小葱，鲜）"],
    "葱花": ["葱（小葱，鲜）"],
    "生姜": ["姜（鲜）［黄姜］"],
    "姜": ["姜（鲜）［黄姜］"],
    "西红柿": ["番茄［西红柿］"],
    "土豆": ["马铃薯［土豆、洋芋］"],
    "红薯": ["甘薯（红心）［山芋、红薯］"],
    "西兰花": ["西兰花［绿菜花］"],
    "生菜": ["生菜［叶用莴苣］"],
    "青菜": ["小白菜［青菜］", "油菜"],
    "菠菜": ["菠菜（鲜）［赤根菜］"],
    "豆腐": ["豆腐（代表值）", "豆腐（北豆腐）", "豆腐（内酯）"],
    "全麦面包": ["面包（全麦）", "全麦面包", "面包"],
}


def _to_float(val: str | None) -> float:
    if not val:
        return 0.0
    try:
        return round(float(val), 2)
    except ValueError:
        return 0.0


ATTRIBUTE_GROUPS = (
    ({"脱脂", "低脂", "半脱脂"}, {"全脂"}),
    ({"无糖", "零糖", "不加糖"}, {"含糖", "甜"}),
    ({"瘦"}, {"肥", "肥瘦", "五花"}),
    ({"生", "生肉", "原料"}, {"熟", "即食", "成品"}),
)
BRANDS = ("麦当劳", "肯德基", "瑞幸", "山姆", "星悦食家", "康比特", "奥普帝蒙")


def _normalize_name(value: str) -> str:
    return re.sub(r"[（(［\[][^）)］\]]*[）)］\]]", "", value).strip().lower()


def _score_match(query: str, name: str, aliases: str = "") -> float:
    q = query.strip().lower()
    n = name.strip().lower()
    normalized = _normalize_name(n)
    alias_list = [a.strip().lower() for a in aliases.split("|") if a.strip()]
    bracket_aliases = re.findall(r"[［\[]([^］\]]+)[］\]]", n)
    for value in bracket_aliases:
        alias_list.extend(x.strip().lower() for x in re.split(r"[，,、/\s]+", value) if x.strip())
    searchable = [n, normalized, *alias_list]
    score = 0.0
    if q == n or q in alias_list:
        score = 1.0
    elif q == normalized:
        score = 0.97 if any(k in n for k in ("代表值", "均值", "蒸", "瘦")) else 0.94
    elif any(q in alias for alias in alias_list):
        score = 0.88
    elif q in n:
        score = max(0.45, 0.82 - max(0, len(n) - len(q)) * 0.008)
    elif normalized in q and len(normalized) >= 3:
        score = 0.65
    else:
        score = SequenceMatcher(None, q, normalized).ratio() * 0.55
    for preferred, opposite in ATTRIBUTE_GROUPS:
        if any(term in q for term in preferred) and any(term in " ".join(searchable) for term in opposite):
            return 0.0
        if any(term in q for term in opposite) and any(term in " ".join(searchable) for term in preferred):
            return 0.0
    query_brands = {brand for brand in BRANDS if brand in q}
    item_brands = {brand for brand in BRANDS if any(brand in value for value in searchable)}
    if query_brands and not query_brands.issubset(item_brands):
        return 0.0
    if score < 1.0 and not query_brands and not any(term in q for term in ("复合", "清汤", "熟")) and item_brands:
        score = min(score, 0.44)
    return score


def search_food(
    query: str,
    limit: int = 2,
    *,
    my_foods_rows: list[dict[str, str]] | None = None,
    cfcd_rows: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    terms = [query] + QUERY_SYNONYMS.get(query.strip(), [])
    personal_rows = read_csv_rows(MY_FOODS_PATH) if my_foods_rows is None else my_foods_rows
    db_rows = read_csv_rows(CFCD_DB_PATH) if cfcd_rows is None else cfcd_rows

    # Tier 1: Personal food library
    tier1_hits: list[tuple[float, dict[str, Any]]] = []
    for row in personal_rows:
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
    for row in db_rows:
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
                        "edible_pct": _to_float(row.get("edible_pct")) if row.get("edible_pct") not in (None, "") else 100.0,
                        **({"data_warning": "数据库热量为 0，但三大营养素合计超过 1g，请人工复核。"}
                           if _to_float(row.get("calories_kcal")) == 0 and sum(_to_float(row.get(k)) for k in ("protein_g", "fat_g", "carbs_g")) > 1
                           else ({"data_warning": "膳食纤维高于总碳水，请人工复核。"}
                                 if _to_float(row.get("carbs_g")) < _to_float(row.get("fiber_g")) else {})),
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
            "tier1"
            if tier1_hits and tier1_hits[0][0] >= 0.75
            else (
                "tier2_check_state"
                if tier2_hits and tier2_hits[0][0] >= 0.6
                else "miss_try_web"
            )
        ),
    }


def add_personal_food(args: argparse.Namespace) -> dict[str, Any]:
    rows = read_csv_rows(MY_FOODS_PATH)
    clean_name = sanitize_csv_text(args.name)
    existing_idx = next(
        (i for i, r in enumerate(rows) if r.get("name", "").strip().lower() == clean_name.lower()),
        None,
    )
    existing = rows[existing_idx] if existing_idx is not None else None

    if existing is not None:
        # Partial CLI updates inherit omitted fields (None) so alias-only updates never zero nutrition data!
        existing_tag = parse_audit_tag(existing.get("notes", ""))
        aliases_val = sanitize_csv_text(args.aliases) if args.aliases is not None else existing.get("aliases", "")
        serving_val = (
            str(valid_number(args.default_serving, "default-serving", positive=True))
            if args.default_serving is not None
            else existing.get("default_serving_g", "")
        )
        kcal_val = f"{valid_number(args.kcal, 'kcal'):.1f}" if args.kcal is not None else existing.get("calories_kcal", "0.0")
        protein_val = f"{valid_number(args.protein, 'protein'):.1f}" if args.protein is not None else existing.get("protein_g", "0.0")
        fat_val = f"{valid_number(args.fat, 'fat'):.1f}" if args.fat is not None else existing.get("fat_g", "0.0")
        carbs_val = f"{valid_number(args.carbs, 'carbs'):.1f}" if args.carbs is not None else existing.get("carbs_g", "0.0")
        fiber_val = f"{valid_number(args.fiber, 'fiber'):.1f}" if args.fiber is not None else existing.get("fiber_g", "0.0")
        source_val = sanitize_csv_text(args.source) if args.source is not None else existing.get("source", "personal")
        if args.notes is not None:
            clean_notes = strip_audit_tags(args.notes)
            if ANY_AUDIT_TOKEN_RE.search(clean_notes):
                raise ValueError("--notes 不应手工携带审核标记文本，请通过审核确认流程打标")
        else:
            clean_notes = strip_audit_tags(existing.get("notes", ""))
    else:
        existing_tag = None
        aliases_val = sanitize_csv_text(args.aliases or "")
        serving_val = (
            str(valid_number(args.default_serving, "default-serving", positive=True))
            if args.default_serving is not None
            else ""
        )
        kcal_val = f"{valid_number(0.0 if args.kcal is None else args.kcal, 'kcal'):.1f}"
        protein_val = f"{valid_number(0.0 if args.protein is None else args.protein, 'protein'):.1f}"
        fat_val = f"{valid_number(0.0 if args.fat is None else args.fat, 'fat'):.1f}"
        carbs_val = f"{valid_number(0.0 if args.carbs is None else args.carbs, 'carbs'):.1f}"
        fiber_val = f"{valid_number(0.0 if args.fiber is None else args.fiber, 'fiber'):.1f}"
        source_val = sanitize_csv_text(args.source if args.source is not None else "personal")
        clean_notes = strip_audit_tags(args.notes or "")
        if ANY_AUDIT_TOKEN_RE.search(clean_notes):
            raise ValueError("--notes 不应手工携带审核标记文本，请通过审核确认流程打标")

    new_row = {
        "name": clean_name,
        "aliases": aliases_val,
        "default_serving_g": serving_val,
        "calories_kcal": kcal_val,
        "protein_g": protein_val,
        "fat_g": fat_val,
        "carbs_g": carbs_val,
        "fiber_g": fiber_val,
        "source": source_val,
        "notes": clean_notes,
    }

    audit_tag_action = "none"
    if existing_idx is not None and existing is not None and existing_tag is not None:
        if existing_tag["valid"] and existing_tag["status"] in ("both_verified", "agy_only"):
            try:
                same_substantive = _substantive_food_key(existing) == _substantive_food_key(new_row)
            except ValueError:
                same_substantive = False
            if same_substantive:
                new_row["notes"] = (
                    f"{clean_notes} {existing_tag['raw_tag']}" if clean_notes else existing_tag["raw_tag"]
                )
                audit_tag_action = "preserved"
            else:
                audit_tag_action = "cleared"
        elif existing_tag["status"] == "invalid_tag":
            audit_tag_action = "cleared_invalid"
        rows[existing_idx] = new_row
        updated = True
    else:
        rows.append(new_row)
        updated = False

    write_csv_rows(MY_FOODS_PATH, MY_FOODS_HEADERS, rows)
    return {
        "ok": True,
        "action": "updated" if updated else "inserted",
        "audit_tag_action": audit_tag_action,
        "food": new_row,
    }


def _today_context() -> dict[str, Any]:
    now_bj = now_beijing()
    day = now_bj.strftime("%Y-%m-%d")
    creatine_g = 0.0
    for row in read_csv_rows(SUPPLEMENTS_PATH):
        if row.get("date") == day:
            creatine_g = _to_float(row.get("creatine_g"))
            break
    try:
        target = float(load_profile().get("goal", {}).get("creatine_daily_target_g", 5))
    except Exception:
        target = 5.0
    mpath = meal_file_for_date(day)
    return {
        "date": day,
        "time": now_bj.strftime("%H:%M"),
        "meal_file": f"data/meals/{mpath.name}",
        "creatine_g": creatine_g,
        "creatine_target_g": target,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="食物营养三级查表与个人库管理")
    parser.add_argument("queries", nargs="*", help="待查询的食物名称（可一次传多个）")
    parser.add_argument("--limit", type=int, default=2, help="每级最多返回条数（默认 2）")
    parser.add_argument("--add-personal", action="store_true", help="添加或更新个人常用食物库")
    parser.add_argument("--name", default="", help="食物名称")
    parser.add_argument("--aliases", default=None, help="别名，用 | 分隔")
    parser.add_argument("--default-serving", type=float, default=None, help="默认一份克重 (g)")
    parser.add_argument("--kcal", type=float, default=None, help="每100g热量 (kcal)")
    parser.add_argument("--protein", type=float, default=None, help="每100g蛋白质 (g)")
    parser.add_argument("--fat", type=float, default=None, help="每100g脂肪 (g)")
    parser.add_argument("--carbs", type=float, default=None, help="每100g碳水 (g)")
    parser.add_argument("--fiber", type=float, default=None, help="每100g膳食纤维 (g)")
    parser.add_argument("--source", default=None, help="数据来源 (label_photo/web_official/personal)")
    parser.add_argument("--notes", default=None, help="备注")
    args = parser.parse_args()

    if args.add_personal:
        if not args.name.strip():
            print(json.dumps({"ok": False, "error": "--add-personal 需要提供 --name"}, ensure_ascii=False), file=sys.stderr)
            sys.exit(1)
        try:
            print(compact_json(add_personal_food(args)))
        except Exception as exc:
            print(compact_json({"ok": False, "error": str(exc)}), file=sys.stderr)
            sys.exit(1)
        return

    if not args.queries:
        parser.print_help()
        sys.exit(1)

    personal_rows = read_csv_rows(MY_FOODS_PATH)
    cfcd_rows = read_csv_rows(CFCD_DB_PATH)
    results = [
        search_food(q, limit=args.limit, my_foods_rows=personal_rows, cfcd_rows=cfcd_rows)
        for q in args.queries
    ]
    print(compact_json({"ok": True, "today": _today_context(), "results": results}))


if __name__ == "__main__":
    main()
