import argparse
import asyncio
import json
import math
import os
import random
import re
import uuid
from contextlib import closing
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.async_api import async_playwright
from psycopg2.extras import RealDictCursor

import enrich_companies
import magento_cart_agent as cart_agent
from browser_use import Agent, Browser
from qscript import INJECT_EFFECTS_SCRIPT
from video_client import UploadVideo


ADDRESS_FIELDS = ("postcode", "city", "street", "house_no")
SUGGESTIONS = ".q-autocomplete-suggestion, [role=option], [role=listbox] li"
POSTCODE_FIELDS = 'input[name="postcode"], input[autocomplete="postal-code"], input[name="billing[postcode]"]'


def companies(company, limit, replace=False):
    query = """SELECT c.* FROM companies c LEFT JOIN videos v
        ON c.company_name = v.company_name
        WHERE (%s OR v.company_name IS NULL OR NULLIF(TRIM(v.video_url), '') IS NULL)
        AND (%s IS NULL OR c.company_name = %s) ORDER BY c.id LIMIT %s"""
    with closing(enrich_companies.get_connection()) as conn, conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query, (replace, company, company, limit))
            return cur.fetchall()


def ensure_address(row):
    missing = lambda value: not value or not str(value).strip()
    source = "db"
    if any(missing(row[field]) for field in ADDRESS_FIELDS):
        source = "impressum"
        key = os.getenv("DEEPSEEK_API_KEY", "").strip()
        if not key:
            raise RuntimeError("DEEPSEEK_API_KEY is required for address extraction")
        enrich_companies.process_company(row, key, os.getenv("DEEPSEEK_MODEL", "deepseek-chat"))
        with closing(enrich_companies.get_connection()) as conn, conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT status, raw_json FROM companies WHERE id = %s", (row["id"],))
                extraction = cur.fetchone()
                raw = (extraction["raw_json"] or {}) if extraction["status"] in (0, 3) else {}
                address = raw.get("postal_address") or {}
                for field in ADDRESS_FIELDS:
                    if missing(row[field]) and address.get(field):
                        row[field] = str(address[field]).strip()
                status = 3 if any(missing(row[field]) for field in ADDRESS_FIELDS) else 0
                cur.execute("""UPDATE companies SET
                    postcode = COALESCE(NULLIF(TRIM(postcode), ''), %s),
                    city = COALESCE(NULLIF(TRIM(city), ''), %s),
                    street = COALESCE(NULLIF(TRIM(street), ''), %s),
                    house_no = COALESCE(NULLIF(TRIM(house_no), ''), %s),
                    status = %s, updated_at = NOW() WHERE id = %s""",
                    (*(row[field] for field in ADDRESS_FIELDS), status, row["id"]))
    return source, all(not missing(row[field]) for field in ADDRESS_FIELDS)


async def first_visible(page, selector):
    items = page.locator(selector)
    for index in range(await items.count()):
        item = items.nth(index)
        if await item.is_visible():
            return item
    raise RuntimeError(f"Visible field not found: {selector}")


async def legacy_cart_verified(page):
    cart_link = page.locator('a[href*="checkout/cart"]').first
    if not await cart_link.count():
        return False
    href = await cart_link.get_attribute("href")
    cart_url = urljoin(page.url, href or "")
    if urlparse(cart_url).netloc != urlparse(page.url).netloc:
        return False
    response = await page.request.get(cart_url, timeout=30000)
    if not response.ok:
        return False
    soup = BeautifulSoup(await response.text(), "html.parser")
    return bool(soup.select_one('#shopping-cart-table tbody tr .product-name, #shopping-cart-table tbody tr a.product-image'))


async def find_checkout_postcode(page):
    try:
        return await first_visible(page, POSTCODE_FIELDS)
    except RuntimeError:
        guest = page.locator('[id="login:guest"]')
        continue_button = page.locator('#onepage-guest-register-button')
        if not await guest.count() or not await guest.is_visible() or not await continue_button.count():
            raise
        await guest.check()
        await continue_button.click()
        await page.locator('input[name="billing[postcode]"]').first.wait_for(state="visible", timeout=15000)
        return await first_visible(page, POSTCODE_FIELDS)


async def click_smoothly(page, locator, cursor):
    visible = await locator.evaluate("""element => {
        const rect = element.getBoundingClientRect();
        const x = rect.left + rect.width / 2;
        const y = rect.top + rect.height / 2;
        const hit = document.elementFromPoint(x, y);
        const input = element.matches('input, select, textarea');
        const fits = !input || (rect.top >= 80 && rect.bottom <= window.innerHeight - 40);
        return fits && (hit === element || element.contains(hit));
    }""")
    if not visible:
        await locator.evaluate("""element => new Promise(resolve => {
            element.scrollIntoView({block: 'center', inline: 'center', behavior: 'smooth'});
            const started = performance.now();
            let previous = null;
            let settledFrames = 0;
            function check() {
                const rect = element.getBoundingClientRect();
                const current = [rect.left, rect.top];
                if (previous && Math.abs(current[0] - previous[0]) < 0.5 &&
                    Math.abs(current[1] - previous[1]) < 0.5) {
                    settledFrames++;
                } else {
                    settledFrames = 0;
                }
                previous = current;
                if ((performance.now() - started > 150 && settledFrames >= 5) ||
                    performance.now() - started > 3000) {
                    resolve();
                } else {
                    requestAnimationFrame(check);
                }
            }
            requestAnimationFrame(check);
        })""")
    box = await locator.bounding_box()
    if not box:
        raise RuntimeError("Cannot locate element for mouse click")
    x = box["x"] + box["width"] / 2
    y = box["y"] + box["height"] / 2
    start_x, start_y = cursor
    for step in range(1, 36):
        progress = step / 35
        eased = 0.5 - 0.5 * math.cos(math.pi * progress)
        await page.mouse.move(start_x + (x - start_x) * eased, start_y + (y - start_y) * eased)
        await page.wait_for_timeout(15)
    cursor[:] = [x, y]
    await page.wait_for_timeout(150)
    hit_target = await locator.evaluate("""(element, point) => {
        const hit = document.elementFromPoint(point.x, point.y);
        return hit === element || element.contains(hit);
    }""", {"x": x, "y": y})
    if not hit_target:
        raise RuntimeError("Target is covered or moved before the click")
    await page.mouse.click(x, y)
    if await locator.evaluate("element => element.tagName === 'SELECT'"):
        await page.keyboard.press("Escape")
    await page.wait_for_timeout(180)


async def type_humanly(page, value):
    for character in str(value):
        await page.keyboard.type(character)
        await page.wait_for_timeout(random.randint(120, 220))


async def clear_field(page, field, cursor):
    await click_smoothly(page, field, cursor)
    if not await field.evaluate("element => document.activeElement === element"):
        raise RuntimeError("Input did not receive focus after clicking")
    await page.keyboard.press("ControlOrMeta+A")
    await page.keyboard.press("Backspace")


def suggestion_matches(text, value, postcode=None, city=None):
    text = text.strip().casefold()
    expected = value.strip().casefold()
    if text == expected or (postcode and text == f"{postcode} {expected}".casefold()):
        return True
    if city and "," in text:
        street, suggested_city = (part.strip() for part in text.split(",", 1))
        street = re.sub(r"str\.?$", "strasse", street)
        expected = re.sub(r"str\.?$", "strasse", expected)
        return street == expected and suggested_city == city.strip().casefold()
    return False


def normalize_street(value):
    text = " ".join(value.strip().casefold().split())
    text = re.sub(r"str\.?(?=\s|$)", "strasse", text)
    text = re.sub(r"\s+strasse(?=\s|$)", "strasse", text)
    return re.sub(r"(?<=\d)\s+(?=[a-z]\b)", "", text)


def normalize_house_number(value):
    return re.sub(r"(?<=\d)\s+(?=[a-z]\b)", "", value.strip().casefold())


async def choose_suggestion(page, field, value, cursor, postcode=None, city=None):
    await clear_field(page, field, cursor)
    for index, letter in enumerate(value):
        await page.keyboard.type(letter)
        await page.wait_for_timeout(random.randint(500, 700))
        options = page.locator(SUGGESTIONS)
        for option_index in range(await options.count()):
            option = options.nth(option_index)
            if await option.is_visible():
                text = await option.inner_text()
                if suggestion_matches(text, value, postcode, city):
                    await click_smoothly(page, option, cursor)
                    return "suggested"
        if index < len(value) - 1:
            current = (await field.input_value()).strip()
            if city:
                matches = normalize_street(current) == normalize_street(value)
            else:
                matches = current.casefold() == value.strip().casefold()
            if matches:
                return "autofilled"
    raise RuntimeError(f"No matching suggestion for {value}")


async def record_address(page, row, path, width, height):
    postcode = await first_visible(page, POSTCODE_FIELDS)
    city = await first_visible(page, 'input[name="city"], input[autocomplete="address-level2"], input[name="billing[city]"]')
    street = await first_visible(page, 'input[name="street[0]"], input[name="street"], input[autocomplete="address-line1"], input[name="billing[street][]"]')
    country = await first_visible(page, 'select[name="country_id"], select[autocomplete="country"], select[name="billing[country_id]"]')
    await postcode.scroll_into_view_if_needed()
    await page.evaluate(INJECT_EFFECTS_SCRIPT)
    cursor = [width / 2, height / 2]
    await page.mouse.move(*cursor)
    await page.screencast.start(path=str(path), size={"width": width, "height": height})
    try:
        await page.wait_for_timeout(500)
        if await country.input_value() != "DE":
            await click_smoothly(page, country, cursor)
            await country.select_option(value="DE")
        if await country.input_value() != "DE":
            raise RuntimeError("Country selection failed")
        city_preexisting = (await city.input_value()).strip().casefold() == row["city"].strip().casefold()
        if (await postcode.input_value()).strip() != str(row["postcode"]).strip():
            await clear_field(page, postcode, cursor)
            await type_humanly(page, row["postcode"])
        for _ in range(10):
            await page.wait_for_timeout(300)
            if (await city.input_value()).strip().casefold() == row["city"].strip().casefold():
                break
        city_matches = (await city.input_value()).strip().casefold() == row["city"].strip().casefold()
        autofilled = city_matches and not city_preexisting
        if not city_matches:
            outcome = await choose_suggestion(page, city, row["city"], cursor, str(row["postcode"]))
            autofilled = outcome == "autofilled"
        street_value = normalize_street(await street.input_value())
        expected_street = normalize_street(row["street"])
        full_street = normalize_street(f"{row['street']} {row['house_no']}")
        street_suggested = False
        if street_value not in (expected_street, full_street):
            outcome = await choose_suggestion(page, street, row["street"], cursor, city=row["city"])
            street_suggested = outcome == "suggested"
            street_value = normalize_street(await street.input_value())
        house = page.locator('input[name="house_no"], input[name="house_number"]')
        if not await house.count():
            house = page.get_by_label(re.compile(r"hausnummer|house\s*(number|no)", re.I))
        separate_house = await house.count() and await house.first.is_visible()
        if separate_house:
            if normalize_house_number(await house.first.input_value()) != normalize_house_number(row["house_no"]):
                await clear_field(page, house.first, cursor)
                await type_humanly(page, row["house_no"])
        elif street_value != full_street:
            await click_smoothly(page, street, cursor)
            await street.press("End")
            await type_humanly(page, " " + row["house_no"])
        await page.wait_for_timeout(1000)
        if (await postcode.input_value()).strip() != str(row["postcode"]).strip():
            raise RuntimeError("Postcode changed during address entry")
        if (await city.input_value()).strip().casefold() != row["city"].strip().casefold():
            raise RuntimeError("City does not match the requested address")
        expected_final_street = expected_street if separate_house else full_street
        if normalize_street(await street.input_value()) != expected_final_street:
            raise RuntimeError("Street does not match the requested address")
        if separate_house and normalize_house_number(await house.first.input_value()) != normalize_house_number(row["house_no"]):
            raise RuntimeError("House number does not match the requested address")
        return autofilled, city_preexisting and city_matches, street_suggested
    finally:
        await page.screencast.stop()


async def run(args):
    extension = Path(args.extension_dir).resolve()
    manifest = extension / "manifest.json"
    if not manifest.is_file():
        raise RuntimeError(f"Extension manifest not found: {manifest}")
    rows = companies(args.company, args.limit, args.replace)
    results = []
    if not rows:
        Path(args.output).write_text("[]", encoding="utf-8")
        return results
    Path(args.video_dir).mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw:
        port = cart_agent.find_free_port()
        context = await pw.chromium.launch_persistent_context(
            str(Path(args.profile_dir).resolve()), headless=False,
            args=[f"--remote-debugging-port={port}", f"--disable-extensions-except={extension}", f"--load-extension={extension}"],
            viewport={"width": args.width, "height": args.height}, locale="de-DE")
        browser = Browser(cdp_url=f"http://127.0.0.1:{port}", keep_alive=True)
        try:
            for row in rows:
                result = {"company_name": row["company_name"], "status": "error", "video_path": None,
                          "video_url": None, "address_source": None, "country": "DE",
                          "city_autofilled": None, "city_preexisting": None,
                          "street_suggested": False, "error": None}
                try:
                    result["address_source"], complete = await asyncio.to_thread(ensure_address, row)
                    if not complete:
                        result["status"] = "address_incomplete"
                        raise RuntimeError("Address is incomplete")
                    if not row.get("web"):
                        raise RuntimeError("Company website is missing")
                    url = cart_agent.normalize_url(row["web"])
                    cart_agent._CURRENT_CDP_URL = f"http://127.0.0.1:{port}"
                    cart_agent._CURRENT_TARGET_URL = url
                    task = cart_agent.build_task_prompt(url) + "\nNever submit or place an order."
                    agent = Agent(task=task, llm="deepseek:deepseek-chat",
                                  browser=browser, tools=cart_agent.tools, use_vision=False)
                    await agent.run(max_steps=args.max_steps, timeout=args.timeout)
                    ground = await cart_agent.inspect_site_ground_truth(cart_agent._CURRENT_CDP_URL, url)
                    page = context.pages[-1]
                    if not ground["cart"]["in_cart"] and not (
                        ground["platform"] == "magento" and await legacy_cart_verified(page)
                    ):
                        raise RuntimeError("Magento cart could not be verified")
                    await find_checkout_postcode(page)
                    styles = page.locator('link[href^="chrome-extension://"][href*="qAutocomplete.css"]')
                    if not await styles.count():
                        raise RuntimeError("QWFV content script was not detected")
                    name = re.sub(r"[^a-zA-Z0-9._-]+", "_", row["company_name"])
                    path = (Path(args.video_dir) / f"{row['id']}_{name}.webm").resolve()
                    pending_path = path.with_name(f"{path.stem}_{uuid.uuid4().hex}.webm")
                    result["video_path"] = str(pending_path)
                    result["city_autofilled"], result["city_preexisting"], result["street_suggested"] = await record_address(
                        page, row, pending_path, args.width, args.height
                    )
                    pending_path.replace(path)
                    result["video_path"] = str(path)
                    result["video_url"] = await asyncio.to_thread(UploadVideo, args.server, str(path), row["company_name"])
                    with closing(enrich_companies.get_connection()) as conn, conn:
                        with conn.cursor() as cur:
                            cur.execute("UPDATE companies SET status = 0, updated_at = NOW() WHERE id = %s", (row["id"],))
                    result["status"] = "ok"
                except Exception as exc:
                    result["error"] = str(exc)
                results.append(result)
                Path(args.output).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
                print(json.dumps(result, ensure_ascii=True))
                if args.stop_on_first and result["status"] == "ok":
                    break
        finally:
            try:
                await browser.stop()
            finally:
                await context.close()
    return results


def main():
    parser = argparse.ArgumentParser(description="Record Magento address entry with QWFV")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--company")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--extension-dir")
    parser.add_argument("--profile-dir")
    parser.add_argument("--server", default="http://127.0.0.1:8000")
    parser.add_argument("--video-dir", default="address_video")
    parser.add_argument("--output", default="address_results.json")
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    parser.add_argument("--max-steps", type=int, default=40)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--stop-on-first", action="store_true")
    parser.add_argument("--replace", action="store_true", help="Re-record an existing video for --company")
    args = parser.parse_args()
    if args.replace and not args.company:
        parser.error("--replace requires --company")
    load_dotenv(args.env_file)
    args.extension_dir = args.extension_dir or os.getenv("QWFV_EXTENSION_DIR", "extensions/qwfv")
    args.profile_dir = args.profile_dir or os.getenv("QWFV_PROFILE_DIR", ".chrome-profile")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
