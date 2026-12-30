#!/usr/bin/env python3
"""Generate Jajā Boutique's X Shopping Manager feed from the public storefront.

Read-only: this script only sends GET requests to the public online store.
Python standard library only; no credentials required.
"""

import csv
import io
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

BASE = "https://www.jajaboutique.fr"
OUTPUT = Path(__file__).resolve().with_name("flux-x.csv")
COLUMNS = [
    "id", "title", "description", "availability", "condition", "price",
    "link", "image_link", "additional_image_link", "brand", "item_group_id",
    "product_type", "sale_price",
]
REQUIRED = [
    "id", "title", "description", "availability", "condition", "price",
    "link", "image_link", "brand",
]
BLOCK_TAGS = {
    "p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6",
    "section", "article", "blockquote", "tr", "table", "hr",
}


def retry_delay(error, attempt):
    delay = 15 * (2 ** attempt)
    value = error.headers.get("Retry-After") if isinstance(error, HTTPError) and error.headers else None
    if value:
        try:
            delay = max(delay, float(value))
        except ValueError:
            try:
                target = parsedate_to_datetime(value)
                delay = max(delay, (target - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError):
                pass
    return delay + 1


def fetch_json(path):
    url = BASE + path
    request = Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; JajaProductFeed/1.0)",
        "Accept": "application/json",
        "Accept-Language": "fr-FR,fr;q=0.9",
        # Shopify otherwise selects a market from the runner's IP address.
        "Cookie": "localization=FR; cart_currency=EUR",
    })
    attempts = 5
    for attempt in range(attempts):
        try:
            with urlopen(request, timeout=45) as response:
                language = response.headers.get("Content-Language", "")
                data = json.loads(response.read().decode("utf-8"))
                return data, language
        except HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504) or attempt == attempts - 1:
                raise
            delay = retry_delay(error, attempt)
        except (URLError, TimeoutError, ConnectionError) as error:
            if attempt == attempts - 1:
                raise
            delay = retry_delay(error, attempt)
        if delay > 180:
            raise RuntimeError(f"Server requested a retry delay of {delay:.0f}s; keeping previous feed.")
        print(f"Temporary fetch error for {url}; retrying in {delay:.0f}s.", file=sys.stderr)
        time.sleep(delay)
    raise RuntimeError("Unreachable")


def fetch_products():
    products = []
    seen = set()
    page = 1
    while True:
        query = urlencode({"limit": 250, "page": page, "country": "FR"})
        data, language = fetch_json("/products.json?" + query)
        batch = data.get("products") if isinstance(data, dict) else None
        if not isinstance(batch, list):
            raise RuntimeError(f"Unexpected response on page {page}; keeping previous feed.")
        if batch and language and not language.lower().endswith("-fr"):
            raise RuntimeError(f"Expected the French market, got Content-Language {language!r}; keeping previous feed.")
        if not batch:
            break
        for product in batch:
            if product["id"] in seen:
                raise RuntimeError("Duplicate product during pagination; keeping previous feed.")
            seen.add(product["id"])
            products.append(product)
        # A short page is the last page because limit is the requested page size.
        if len(batch) < 250:
            break
        page += 1
        time.sleep(3)
    if not products:
        raise RuntimeError("The store returned no products; keeping previous feed.")
    return products


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        if tag in BLOCK_TAGS:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1
        if tag in BLOCK_TAGS:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain_text(value):
    parser = TextExtractor()
    parser.feed(value or "")
    parser.close()
    return " ".join("".join(parser.parts).split())


def truncate(value, limit):
    if len(value) <= limit:
        return value
    cut = value[: limit - 1]
    if " " in cut and value[limit - 1] != " ":
        shorter = cut.rsplit(" ", 1)[0]
        if shorter:
            cut = shorter
    return cut.rstrip() + "…"


def money(value):
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"Invalid price: {value!r}")
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def image_url(image):
    src = image.get("src") or ""
    if src.startswith("//"):
        src = "https:" + src
    elif src.startswith("http://"):
        src = "https://" + src[len("http://"):]
    if not src:
        return ""
    width, height = image.get("width"), image.get("height")
    if width and height and (width < 500 or height < 500):
        return ""
    parts = urlsplit(src)
    if parts.scheme != "https" or not parts.netloc:
        return ""
    params = parse_qsl(parts.query, keep_blank_values=True)
    if parts.netloc == "cdn.shopify.com" or parts.path.startswith("/cdn/shop/"):
        params = [(k, v) for k, v in params if k != "width"]
        # Keep a uniform, reasonably sized image without upscaling.
        params.append(("width", str(min(width, 1200) if width else 1200)))
    return urlunsplit((
        parts.scheme,
        parts.netloc,
        quote(parts.path, safe="/%:@!$&'()*+;=-._~"),
        urlencode(params, quote_via=quote),
        parts.fragment,
    ))


def build_rows(products):
    rows = []
    ids = set()

    def skip(product, reason, variant=None):
        suffix = f" / variant {variant.get('id')}" if variant else ""
        print(f"SKIPPED: {product.get('title')} ({product.get('id')}){suffix}: {reason}", file=sys.stderr)

    for product in sorted(products, key=lambda p: int(p["id"])):
        variants = product.get("variants") or []
        if not variants:
            skip(product, "no variants")
            continue
        images = []
        for image in sorted(product.get("images") or [], key=lambda i: i.get("position") or 0):
            url = image_url(image)
            if url and url not in images:
                images.append(url)
            elif not url:
                print(f"Ignored unusable image {image.get('id')} of product {product['id']}", file=sys.stderr)
        if not images:
            skip(product, "no usable image of at least 500 x 500 px")
            continue
        title = plain_text(product.get("title"))
        description = plain_text(product.get("body_html"))
        if not description:
            description = title
            print(f"Empty description for product {product['id']}; using its title.", file=sys.stderr)
        multiple = len(variants) > 1

        for variant in variants:
            try:
                variant_id = str(variant["id"])
                if variant_id in ids:
                    raise RuntimeError(f"Duplicate variant id {variant_id}")
                ids.add(variant_id)
                if not isinstance(variant.get("available"), bool):
                    raise ValueError("missing availability")
                current = money(variant["price"])
                compare = money(variant["compare_at_price"]) if variant.get("compare_at_price") not in (None, "") else None
                on_sale = compare is not None and compare > current
                variant_title = plain_text(variant.get("title"))
                full_title = title
                if multiple and variant_title and variant_title != "Default Title":
                    suffix = " - " + variant_title
                    full_title = truncate(title, max(1, 150 - len(suffix))) + suffix
                row = {
                    "id": variant_id,
                    "title": truncate(full_title, 150),
                    "description": truncate(description, 5000),
                    "availability": "in stock" if variant["available"] else "out of stock",
                    "condition": "new",
                    "price": f"{(compare if on_sale else current):.2f} EUR",
                    "link": f"{BASE}/products/{quote(product['handle'], safe='-._~')}?variant={quote(variant_id, safe='')}",
                    "image_link": images[0],
                    "additional_image_link": ",".join(images[1:11]),
                    "brand": "Jajā",
                    "item_group_id": str(product["id"]) if multiple else "",
                    "product_type": plain_text(product.get("product_type")),
                    "sale_price": f"{current:.2f} EUR" if on_sale else "",
                }
                missing = [key for key in REQUIRED if not str(row[key]).strip()]
                if missing:
                    raise ValueError("missing fields: " + ", ".join(missing))
                if len(variant_id) > 100:
                    raise ValueError("variant id longer than 100 characters")
                rows.append(row)
            except (KeyError, ValueError, InvalidOperation) as error:
                skip(product, str(error), variant)
    if not rows:
        raise RuntimeError("No valid feed rows; keeping previous feed.")
    return rows


def write_feed(rows, output=OUTPUT):
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    content = buffer.getvalue().encode("utf-8")
    if output.exists() and output.read_bytes() == content:
        print(f"{output.name} unchanged.")
        return
    fd, temporary = tempfile.mkstemp(prefix=".flux-", dir=output.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.chmod(temporary, 0o644)
        os.replace(temporary, output)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    products = fetch_products()
    rows = build_rows(products)
    write_feed(rows)
    in_stock = sum(row["availability"] == "in stock" for row in rows)
    print(f"{len(products)} products, {len(rows)} rows: {in_stock} in stock, {len(rows) - in_stock} out of stock.")


if __name__ == "__main__":
    main()
