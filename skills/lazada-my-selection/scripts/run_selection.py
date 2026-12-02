#!/usr/bin/env python3
"""Validate selection parameters, filter products and generate a portable report."""

import argparse
import base64
from calendar import monthrange
from collections import Counter
from dataclasses import asdict, dataclass, fields
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import json
import math
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import urlsplit, urlunsplit


MY_TIME = timezone(timedelta(hours=8), "Asia/Kuala_Lumpur")
REASONS = {
    "invalid_product": "商品信息或原链接无效",
    "duplicate": "重复商品",
    "missing_rating": "评分缺失或无效",
    "rating": "评分未达标",
    "missing_sales": "销量缺失或无法精确核验",
    "sales_uncertain": "销量显示下界无法证明严格超过门槛",
    "sales": "销量未达标",
    "missing_listed_at": "明确的商品上架日期缺失或无效",
    "listed_at": "上架日期不在要求范围",
    "missing_price": "价格缺失或无效",
    "price": "价格不在要求范围",
}


def number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (ValueError, TypeError):
        return None
    return parsed if math.isfinite(parsed) else None


@dataclass
class Parameters:
    keyword: str
    platform: str = "lazada"
    site: str = "MY"
    min_rating: float | None = 4.5
    sales_gt: float | None = 100
    listed_within_months: int | None = 6
    max_results: int = 100
    min_price: float | None = None
    max_price: float | None = None

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError("参数文件必须是 JSON 对象")
        unknown = set(data) - {field.name for field in fields(cls)}
        if unknown:
            raise ValueError("未知参数 " + ", ".join(sorted(unknown)))
        if not isinstance(data.get("keyword"), str) or not data["keyword"].strip():
            raise ValueError("请提供商品关键词 keyword")
        params = cls(**data)
        params.keyword = params.keyword.strip()
        if params.platform != "lazada" or params.site != "MY":
            raise ValueError("首版只支持 lazada / MY")
        for name in ("min_rating", "sales_gt", "min_price", "max_price"):
            value = getattr(params, name)
            if value is not None:
                parsed = number(value)
                if parsed is None or parsed < 0:
                    raise ValueError(f"{name} 必须为非负有限数字或 null")
                setattr(params, name, parsed)
        if params.min_rating is not None and params.min_rating > 5:
            raise ValueError("min_rating 范围为 0–5")
        for name in ("max_results", "listed_within_months"):
            value = getattr(params, name)
            if value is None and name == "listed_within_months":
                continue
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} 必须为正整数")
        if (params.min_price is not None and params.max_price is not None
                and params.min_price > params.max_price):
            raise ValueError("最低价格不能超过最高价格")
        return params


def months_before(day, months):
    index = day.year * 12 + day.month - 1 - months
    year, month = divmod(index, 12)
    if year < 1:
        return date.min
    month += 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def safe_url(value, product=False):
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value.strip())
        valid = parsed.scheme in ("http", "https") and parsed.hostname
        if not valid or parsed.username or parsed.password:
            return None
        if product:
            if (parsed.scheme != "https"
                    or parsed.hostname not in ("lazada.com.my", "www.lazada.com.my")
                    or parsed.port not in (None, 443)
                    or not parsed.path.startswith("/products/")):
                return None
        return parsed.geturl()
    except ValueError:
        return None


def normalize_product(raw):
    if not isinstance(raw, dict):
        return None
    url = safe_url(raw.get("url"), product=True)
    title = raw.get("title")
    if not url or not isinstance(title, str) or not title.strip():
        return None
    rating = number(raw.get("rating"))
    if rating is not None and not 0 <= rating <= 5:
        rating = None
    price = number(raw.get("price"))
    if price is not None and price < 0:
        price = None
    sales = raw.get("sales")
    if not isinstance(sales, dict):
        sales = {}
    sales_value = number(sales.get("value"))
    if sales_value is not None and (sales_value < 0 or not sales_value.is_integer()):
        sales_value = None
    sales_kind = sales.get("kind", "unknown")
    if sales_kind not in ("exact", "lower_bound", "approximate", "unknown"):
        sales_kind = "unknown"
    return {
        "id": str(raw.get("id") or ""),
        "title": title.strip(),
        "url": url,
        "image_url": safe_url(raw.get("image_url")),
        "price": price,
        "currency": "MYR",
        "rating": rating,
        "sales": {
            "raw": str(sales.get("raw") or ""),
            "value": sales_value,
            "kind": sales_kind,
            "period": str(sales.get("period") or "未注明"),
        },
        "listed_at": raw.get("listed_at") if isinstance(raw.get("listed_at"), str) else None,
        "collected_at": str(raw.get("collected_at") or ""),
        "evidence": raw.get("evidence") if isinstance(raw.get("evidence"), dict) else {},
    }


def product_key(product):
    parsed = urlsplit(product["url"])
    item_id = re.search(r"-i(\d+)(?:-|\.)", parsed.path)
    if item_id:
        return item_id.group(1)
    return urlunsplit(("https", "www.lazada.com.my", parsed.path.rstrip("/"), "", ""))


def exclusion_reason(product, params, today):
    rating = product["rating"]
    if params.min_rating is not None:
        if rating is None:
            return "missing_rating"
        if rating < params.min_rating:
            return "rating"
    if params.sales_gt is not None:
        sales = product["sales"]
        if sales["value"] is None or sales["kind"] not in ("exact", "lower_bound"):
            return "missing_sales"
        if sales["value"] <= params.sales_gt:
            return "sales_uncertain" if sales["kind"] == "lower_bound" else "sales"
    if params.listed_within_months is not None:
        try:
            listed = date.fromisoformat(product["listed_at"])
        except (ValueError, TypeError):
            return "missing_listed_at"
        if not months_before(today, params.listed_within_months) <= listed <= today:
            return "listed_at"
    if params.min_price is not None or params.max_price is not None:
        price = product["price"]
        if price is None:
            return "missing_price"
        if ((params.min_price is not None and price < params.min_price)
                or (params.max_price is not None and price > params.max_price)):
            return "price"
    return None


def select_products(raw_products, params, today):
    selected, seen = [], set()
    reasons = Counter()
    for raw in raw_products:
        product = normalize_product(raw)
        if product is None:
            reasons["invalid_product"] += 1
            continue
        identity = product_key(product)
        if identity in seen:
            reasons["duplicate"] += 1
            continue
        seen.add(identity)
        reason = exclusion_reason(product, params, today)
        if reason:
            reasons[reason] += 1
        else:
            selected.append(product)
    return selected[:params.max_results], {
        "examined": len(raw_products),
        "eligible": len(selected),
        "returned": min(len(selected), params.max_results),
        "excluded": dict(reasons),
    }


def make_workbook(report):
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "商品"
    sheet.append(["商品", "MYR 价格", "评分", "销量原文", "销量口径", "上架日期", "原商品链接", "图片链接", "采集时间"])
    for product in report["products"]:
        row = [
            product["title"], product["price"], product["rating"],
            product["sales"]["raw"], product["sales"]["period"],
            product["listed_at"], product["url"], product["image_url"], product["collected_at"],
        ]
        sheet.append([ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value for value in row])
        link_cell = sheet.cell(sheet.max_row, 7)
        link_cell.hyperlink = product["url"]
        link_cell.style = "Hyperlink"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for column, width in {"A": 55, "B": 14, "C": 10, "D": 20, "E": 18, "F": 16, "G": 60, "H": 45, "I": 28}.items():
        sheet.column_dimensions[column].width = width
    metadata = workbook.create_sheet("任务信息")
    metadata.append(["项目", "值"])
    metadata.append(["数据类型", report["data_label"]])
    metadata.append(["执行时间", report["generated_at"]])
    metadata.append(["采集状态", report["collection"]["status"]])
    metadata.append(["采集说明", report["collection"].get("message", "")])
    metadata.append(["匹配范围", "平台关键词搜索召回，未做图片或风格语义分类"])
    for key, value in report["params"].items():
        metadata.append([key, json.dumps(value, ensure_ascii=False)])
    for key, value in report["stats"]["excluded"].items():
        metadata.append([REASONS[key], value])
    metadata.column_dimensions["A"].width = 35
    metadata.column_dimensions["B"].width = 100
    for worksheet in workbook:
        for row in worksheet:
            for cell in row:
                # All external strings stay literal, including strings starting with '='.
                if isinstance(cell.value, str):
                    cell.data_type = "s"
        for cell in worksheet[1]:
            cell.font = Font(bold=True)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def write_report(report, output_root):
    root = Path(output_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="lazada-my-", dir=root))
    workbook = make_workbook(report)
    template = (Path(__file__).parent.parent / "assets" / "report.html").read_text(encoding="utf-8")
    payload = json.dumps(report, ensure_ascii=False, allow_nan=False)
    payload = payload.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    html = template.replace("__WORKBOOK_BASE64__", base64.b64encode(workbook).decode("ascii"))
    html = html.replace("__REPORT_JSON__", payload)
    (directory / "report.html").write_text(html, encoding="utf-8")
    (directory / "products.xlsx").write_bytes(workbook)
    (directory / "results.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--params", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--input-json", type=Path)
    parser.add_argument("--browser-path")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--profile-dir", type=Path)
    parser.add_argument("--login", action="store_true")
    parser.add_argument("--max-pages", type=int, default=5)
    parser.add_argument("--detail-limit", type=int, default=30)
    parser.add_argument("--delay", type=float, default=2)
    args = parser.parse_args()
    try:
        params = Parameters.from_dict(json.loads(args.params.read_text(encoding="utf-8")))
        if args.max_pages <= 0 or args.detail_limit < 0 or not math.isfinite(args.delay) or args.delay < 0:
            raise ValueError("max-pages 必须为正数，detail-limit 和 delay 必须为非负数")
        if args.login and (not args.headed or not args.profile_dir):
            raise ValueError("--login 需要同时指定 --headed 和 --profile-dir")
        now = datetime.now(MY_TIME)
        today = now.date()
        data_kind = "live"
        if args.input_json:
            data = json.loads(args.input_json.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("products"), list):
                raise ValueError("导入文件需要包含 products 数组")
            data_kind = "sample" if data.get("data_kind") == "sample" else "import"
            raw_products = data["products"]
            collection = {"status": "imported", "message": "导入数据，未经本次实时采集", "pages": 0}
        else:
            from lazada import collect
            raw_products, collection = collect(params, args, today)
        products, stats = select_products(raw_products, params, today)
        report = {
            "generated_at": now.isoformat(timespec="seconds"),
            "data_kind": data_kind,
            "data_label": {"live": "实时采集（适配器验证中）", "import": "导入数据，未经实时核验", "sample": "测试数据 · 虚构商品，仅验证功能"}[data_kind],
            "params": asdict(params), "collection": collection,
            "stats": stats, "products": products,
        }
        directory = write_report(report, args.output_dir)
        print(json.dumps({
            "status": collection["status"], "data_kind": data_kind,
            "message": collection.get("message", ""), "stats": stats,
            "html": str(directory / "report.html"),
            "excel": str(directory / "products.xlsx"),
            "details": str(directory / "results.json"),
        }, ensure_ascii=False))
        if collection["status"] in ("blocked", "browser_error", "unsupported_page"):
            return 2
        return 3 if collection["status"] == "partial" else 0
    except (ValueError, TypeError, OSError, ImportError, EOFError) as error:
        print(json.dumps({"status": "error", "message": str(error)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    sys.exit(main())
