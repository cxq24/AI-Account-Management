"""Lazada MY browser adapter. Live website compatibility is not yet verified."""

from datetime import datetime
import os
from pathlib import Path
import re
import shutil
import time
from urllib.parse import urlencode, urljoin, urlsplit

from run_selection import MY_TIME, exclusion_reason, normalize_product, number, product_key, select_products


LIST_SCRIPT = """() => {
  const items = window.pageData?.mods?.listItems;
  if (Array.isArray(items)) return {kind:'pageData', items};
  const links = Array.from(document.querySelectorAll('a[href*="/products/"]'));
  const products = links.map(link => {
    const card = link.closest('[data-qa-locator="product-item"], [data-item-id]') || link;
    const image = card.querySelector('img');
    return {
      name:link.getAttribute('title') || link.textContent.trim() || image?.alt,
      productUrl:link.href, image:image?.currentSrc || image?.src,
      cardText:card.innerText
    };
  }).filter(item => item.name);
  return {kind:'dom', items:products};
}"""

DETAIL_SCRIPT = """() => Array.from(document.querySelectorAll('script[type="application/ld+json"]'))
  .map(script => { try { return JSON.parse(script.textContent); } catch { return null; } })
  .filter(Boolean)"""


def parse_sales(raw):
    text = str(raw or "").strip()
    result = {"raw": text, "value": None, "kind": "unknown", "period": "未注明"}
    match = re.fullmatch(r"([\d,]+(?:\.\d+)?)\s*([kKmM]?)\s*(\+?)\s*(?:sold|已售)?", text, re.I)
    if not match:
        return result
    numeric, suffix, plus = match.groups()
    value = number(numeric.replace(",", ""))
    if value is None:
        return result
    value *= {"": 1, "k": 1000, "m": 1000000}[suffix.lower()]
    if not value.is_integer():
        return result
    result["value"] = int(value)
    result["kind"] = "lower_bound" if plus else ("approximate" if suffix else "exact")
    return result


def parse_price(raw):
    if isinstance(raw, str):
        raw = re.sub(r"^(?:RM|MYR)\s*", "", raw.strip(), flags=re.I).replace(",", "")
    return number(raw)


def listing_product(item, source):
    if not isinstance(item, dict):
        return None
    raw_url = item.get("productUrl") or item.get("itemUrl") or ""
    if not isinstance(raw_url, str):
        return None
    raw_sales = item.get("itemSoldCntShow")
    sales_source = "pageData.mods.listItems.itemSoldCntShow"
    if raw_sales is None and source == "dom":
        match = re.search(r"\b[\d,.]+\s*[kKmM]?\+?\s+sold\b", item.get("cardText") or "", re.I)
        raw_sales = match.group(0) if match else None
        sales_source = "商品卡片内明确标注 sold 的文本"
    image = item.get("image")
    if isinstance(image, str):
        image = urljoin("https://www.lazada.com.my", image)
    return normalize_product({
        "id": item.get("itemId") or item.get("nid"),
        "title": item.get("name") or item.get("title"),
        "url": urljoin("https://www.lazada.com.my", raw_url),
        "image_url": image,
        "price": parse_price(item.get("price")),
        "rating": item.get("ratingScore"),
        "sales": parse_sales(raw_sales),
        "listed_at": None,
        "collected_at": datetime.now(MY_TIME).isoformat(timespec="seconds"),
        "evidence": {
            "listing": source,
            "rating": "pageData.mods.listItems.ratingScore" if item.get("ratingScore") is not None else "",
            "sales": sales_source if raw_sales is not None else "",
        },
    })


def jsonld_products(value):
    if isinstance(value, list):
        for entry in value:
            yield from jsonld_products(entry)
    elif isinstance(value, dict):
        kind = value.get("@type")
        if kind == "Product" or isinstance(kind, list) and "Product" in kind:
            yield value
        yield from jsonld_products(value.get("@graph"))


def enrich_product(product, documents):
    for entry in jsonld_products(documents):
        # Use only a product explicitly identifying the detail page we requested.
        candidate_url = entry.get("url") or entry.get("@id")
        if not isinstance(candidate_url, str):
            continue
        candidate = normalize_product({"url": urljoin(product["url"], candidate_url), "title": "identity"})
        if candidate is None or product_key(candidate) != product_key(product):
            continue
        aggregate = entry.get("aggregateRating")
        if isinstance(aggregate, dict) and product["rating"] is None:
            rating = number(aggregate.get("ratingValue"))
            scale = number(aggregate.get("bestRating", 5))
            if rating is not None and 0 <= rating <= 5 and scale == 5:
                product["rating"] = rating
                product["evidence"]["rating"] = "商品 JSON-LD aggregateRating.ratingValue，5 分制"
        offers = entry.get("offers")
        if isinstance(offers, dict) and offers.get("priceCurrency") == "MYR" and product["price"] is None:
            product["price"] = parse_price(offers.get("price"))
            product["evidence"]["price"] = "商品 JSON-LD offers.price，MYR"
        published = entry.get("datePublished")
        if isinstance(published, str):
            product["listed_at"] = published[:10]
            product["evidence"]["listed_at"] = "相同商品 JSON-LD datePublished"
        break
    return product


def inherited_proxy():
    proxy_url = (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
                 or os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy"))
    if not proxy_url:
        return None
    parsed = urlsplit(proxy_url)
    if not parsed.hostname or not parsed.scheme:
        raise ValueError("继承的代理配置格式无效")
    server = f"{parsed.scheme}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    proxy = {"server": server}
    if parsed.username:
        from urllib.parse import unquote
        proxy["username"] = unquote(parsed.username)
        proxy["password"] = unquote(parsed.password or "")
    bypass = os.environ.get("NO_PROXY") or os.environ.get("no_proxy")
    if bypass:
        proxy["bypass"] = bypass
    return proxy


def blocked_page(page, response):
    if response is not None and response.status in (401, 403, 429):
        return f"网站返回 HTTP {response.status}，需要检查访问或登录状态"
    url = page.url.lower()
    if any(part in url for part in ("captcha", "punish", "/login", "/user/login")):
        return "进入登录或访问验证页面，需要用户处理后重试"
    title = page.title().lower()
    if any(part in title for part in ("access denied", "verify you are human", "验证码", "security verification")):
        return "网站要求访问验证，需要用户处理后重试"
    return None


def collect(params, options, today):
    from playwright.sync_api import Error, sync_playwright

    products, seen = [], set()
    state = {"status": "budget_reached", "pages": 0, "details": 0, "message": ""}
    context = browser = None
    try:
        with sync_playwright() as runtime:
            executable = options.browser_path or shutil.which("chromium") or shutil.which("google-chrome")
            launch = {"headless": not options.headed}
            if executable:
                launch["executable_path"] = executable
            proxy = inherited_proxy()
            if proxy:
                launch["proxy"] = proxy
            try:
                if options.profile_dir:
                    profile = Path(options.profile_dir).resolve()
                    profile.mkdir(parents=True, exist_ok=True)
                    context = runtime.chromium.launch_persistent_context(str(profile), **launch)
                else:
                    browser = runtime.chromium.launch(**launch)
                    context = browser.new_context(locale="en-MY", timezone_id="Asia/Kuala_Lumpur")
            except Error:
                return products, {**state, "status": "browser_error", "message": "浏览器启动失败，请检查浏览器安装、运行权限及专用配置目录是否被占用"}
            context.set_default_timeout(15000)
            page = context.new_page()
            detail = context.new_page()
            try:
                if options.login:
                    page.goto("https://www.lazada.com.my/", wait_until="domcontentloaded", timeout=45000)
                    input("请在打开的浏览器中完成登录，回到终端按回车开始采集。")
                for page_number in range(1, options.max_pages + 1):
                    query = urlencode({"q": params.keyword, "page": page_number})
                    time.sleep(options.delay)
                    response = page.goto("https://www.lazada.com.my/catalog/?" + query,
                                         wait_until="domcontentloaded", timeout=45000)
                    blocked = blocked_page(page, response)
                    if blocked:
                        state.update(status="blocked", message=blocked)
                        break
                    page.wait_for_function("() => Array.isArray(window.pageData?.mods?.listItems) || document.querySelector('a[href*=\"/products/\"]')", timeout=15000)
                    listing = page.evaluate(LIST_SCRIPT)
                    state["pages"] += 1
                    if not listing["items"]:
                        state.update(status="complete", message="已检查到空商品列表，搜索范围受平台返回结果限制")
                        break
                    added = 0
                    for item in listing["items"]:
                        product = listing_product(item, listing["kind"])
                        if product is None or product_key(product) in seen:
                            continue
                        seen.add(product_key(product))
                        added += 1
                        products.append(product)
                        reason = exclusion_reason(product, params, today)
                        if reason in ("missing_rating", "missing_sales", "missing_listed_at", "missing_price") and state["details"] < options.detail_limit:
                            time.sleep(options.delay)
                            detail_response = detail.goto(product["url"], wait_until="domcontentloaded", timeout=45000)
                            blocked = blocked_page(detail, detail_response)
                            if blocked:
                                state.update(status="blocked", message=blocked)
                                break
                            state["details"] += 1
                            product = enrich_product(product, detail.evaluate(DETAIL_SCRIPT))
                        accepted, _ = select_products(products, params, today)
                        if len(accepted) >= params.max_results:
                            state.update(status="limit_reached", message="已收集到设定上限的符合条件商品")
                            break
                    if state["status"] in ("blocked", "limit_reached"):
                        break
                    if not added:
                        state.update(status="partial", message="新页面未发现新商品，已停止以避免重复采集；列表范围未确认穷尽")
                        break
                if state["status"] == "budget_reached":
                    state["message"] = "已达到本次页数预算，平台搜索范围未穷尽"
                if state["details"] >= options.detail_limit:
                    state["message"] += "；详情读取预算已用尽，仍缺失的字段按启用条件排除"
            except Error as error:
                code = re.search(r"net::[A-Z_]+", str(error))
                if code:
                    status = "partial" if products else "blocked"
                    state.update(status=status, message="浏览器访问失败 " + code.group(0) + "，请检查网络策略、代理或网站状态")
                else:
                    status = "partial" if products else "unsupported_page"
                    state.update(status=status, message="页面加载超时或商品结构未识别，需要核查页面与适配器")
            finally:
                context.close()
                if browser:
                    browser.close()
    except Error:
        state.update(status="browser_error", message="Playwright 运行失败，请检查依赖和浏览器安装")
    return products, state
