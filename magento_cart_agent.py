import argparse
import asyncio
import inspect
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from dotenv import load_dotenv
from playwright.async_api import Page, async_playwright

from browser_use import Agent, Browser, Tools

_CURRENT_CDP_URL: str = ""
_CURRENT_TARGET_URL: str = ""

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

STEALTH_INIT_SCRIPT = """
(() => {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
    Object.defineProperty(navigator, 'languages', { get: () => ['de-DE', 'de', 'en-US', 'en'] });
    Object.defineProperty(navigator, 'plugins', {
        get: () => [
            { name: 'Chrome PDF Plugin', filename: 'internal-pdf-viewer' },
            { name: 'Chrome PDF Viewer', filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai' },
            { name: 'Native Client', filename: 'internal-nacl-plugin' }
        ]
    });
    window.chrome = window.chrome || { runtime: {} };
})();
"""


def normalize_url(url: str) -> str:
    url = url.strip()
    return url if "://" in url else "https://" + url


def load_urls(path: Path) -> List[str]:
    if not path.exists():
        raise FileNotFoundError(f"URLs file not found: {path}")
    urls: List[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        urls.append(normalize_url(line))
    return urls


def find_free_port(preferred: int = 9222) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex(("127.0.0.1", preferred)) != 0:
            return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_for_cdp(port: int, timeout: float = 20.0) -> str:
    endpoint = f"http://127.0.0.1:{port}/json/version"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(endpoint, timeout=1.5) as resp:
                if resp.status == 200:
                    return f"http://127.0.0.1:{port}"
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"CDP endpoint did not respond on port {port} within {timeout}s")


def parse_proxy(proxy_url: Optional[str]) -> Optional[Dict[str, str]]:
    if not proxy_url:
        return None
    parsed = urlparse(proxy_url.strip())
    if not parsed.scheme or not parsed.hostname:
        return {"server": proxy_url.strip()}
    server = f"{parsed.scheme}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    cfg: Dict[str, str] = {"server": server}
    if parsed.username:
        cfg["username"] = parsed.username
    if parsed.password:
        cfg["password"] = parsed.password
    return cfg


def _extract_host(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def _host_matches(page_url: str, target_url: str) -> bool:
    if not page_url or not page_url.startswith(("http://", "https://")):
        return False
    p_host = _extract_host(page_url)
    t_host = _extract_host(target_url)
    if not p_host or not t_host:
        return False
    return (
        p_host == t_host
        or p_host.endswith("." + t_host)
        or t_host.endswith("." + p_host)
    )


def _normalize_cart_payload(eval_res: Any) -> Dict[str, Any]:
    if not isinstance(eval_res, dict) or not eval_res.get("found"):
        return {
            "found": False,
            "in_cart": False,
            "summary_count": 0,
            "items_count": 0,
            "subtotal": None,
            "skus": [],
        }

    cart = eval_res.get("cart")
    if not isinstance(cart, dict):
        return {
            "found": True,
            "in_cart": False,
            "summary_count": 0,
            "items_count": 0,
            "subtotal": None,
            "skus": [],
        }

    items = cart.get("items") if isinstance(cart.get("items"), list) else []
    try:
        summary_count = int(cart.get("summary_count") or 0)
    except (TypeError, ValueError):
        summary_count = 0

    items_count = len(items)
    skus: List[str] = []
    for item in items:
        if isinstance(item, dict):
            sku = item.get("product_sku") or item.get("sku")
            if sku:
                skus.append(str(sku))

    subtotal = cart.get("subtotalAmount")
    if subtotal is None:
        subtotal = cart.get("subtotal")

    in_cart = summary_count > 0 or items_count > 0
    return {
        "found": True,
        "in_cart": in_cart,
        "summary_count": summary_count,
        "items_count": items_count,
        "subtotal": subtotal,
        "skus": skus,
    }


async def read_magento_cart_over_cdp(cdp_url: str, target_url: str) -> Dict[str, Any]:
    js = """
    (() => {
        const raw = localStorage.getItem('mage-cache-storage');
        if (raw == null) return { found: false };
        try {
            const data = JSON.parse(raw);
            return { found: true, cart: (data && data.cart) ? data.cart : null };
        } catch (e) {
            return { found: true, cart: null };
        }
    })()
    """
    best = _normalize_cart_payload({"found": False})
    if not cdp_url:
        return best

    async with async_playwright() as p:
        cdp_browser = await p.chromium.connect_over_cdp(cdp_url)
        try:
            matching_pages: List[Page] = []
            for ctx in cdp_browser.contexts:
                for page in ctx.pages:
                    if _host_matches(page.url, target_url):
                        matching_pages.append(page)

            for page in reversed(matching_pages):
                try:
                    raw = await page.evaluate(js)
                    normalized = _normalize_cart_payload(raw)
                    if normalized["in_cart"]:
                        return normalized
                    if normalized["found"] and not best["found"]:
                        best = normalized
                except Exception:
                    continue
        finally:
            await cdp_browser.close()

    return best


async def inspect_site_ground_truth(cdp_url: str, target_url: str) -> Dict[str, Any]:
    inspect_js = """
    (() => {
        const title = document.title || '';
        const html = document.documentElement ? document.documentElement.outerHTML.slice(0, 150000) : '';
        const bodyText = document.body ? document.body.innerText.slice(0, 8000) : '';
        const lsKeys = [];
        try {
            for (let i = 0; i < localStorage.length; i++) {
                lsKeys.push(localStorage.key(i));
            }
        } catch (e) {}

        const cfChallengeEl = Boolean(
            document.querySelector('#challenge-form, #challenge-running, .cf-browser-verification, #cf-wrapper')
        );

        let mageCartRaw = null;
        try {
            mageCartRaw = localStorage.getItem('mage-cache-storage');
        } catch (e) {}

        return {
            url: window.location.href,
            title,
            cfChallengeEl,
            hasShopifyGlobal: typeof window.Shopify !== 'undefined',
            hasShopwareGlobal: typeof window.shopware !== 'undefined',
            lsKeys,
            mageCartRaw,
            htmlSnippet: html,
            bodySnippet: bodyText,
        };
    })()
    """

    report: Dict[str, Any] = {
        "cloudflare": False,
        "cloudflare_markers": [],
        "unreachable": False,
        "platform": "unknown",
        "cart": _normalize_cart_payload({"found": False}),
    }

    async with async_playwright() as p:
        cdp_browser = await p.chromium.connect_over_cdp(cdp_url)
        try:
            matching_pages: List[Page] = []
            all_pages: List[Page] = []
            all_cookies: List[Dict[str, Any]] = []
            for ctx in cdp_browser.contexts:
                try:
                    cookies = await ctx.cookies()
                    all_cookies.extend(cookies)
                except Exception:
                    pass
                for page in ctx.pages:
                    all_pages.append(page)
                    if _host_matches(page.url, target_url):
                        matching_pages.append(page)

            pages_to_check = matching_pages if matching_pages else all_pages[-2:]

            t_host = _extract_host(target_url)
            cf_cookies = [
                c.get("name")
                for c in all_cookies
                if c.get("name") in ("__cf_bm", "cf_clearance")
                and t_host
                and t_host in (c.get("domain") or "").lstrip(".").lower()
            ]

            best_cart = _normalize_cart_payload({"found": False})
            detected_platforms: List[str] = []
            cf_markers: List[str] = []
            unreachable = False

            for page in reversed(pages_to_check):
                if page.url.startswith("chrome-error://"):
                    unreachable = True
                try:
                    info = await page.evaluate(inspect_js)
                except Exception:
                    continue

                info_url = str(info.get("url") or "").lower()
                title_low = (info.get("title") or "").lower()
                body_low = (info.get("bodySnippet") or "").lower()
                html = info.get("htmlSnippet") or ""
                html_low = html.lower()
                ls_keys = [str(k) for k in (info.get("lsKeys") or [])]

                if (
                    info_url.startswith("chrome-error://")
                    or "err_connection_timed_out" in body_low
                    or "err_name_not_resolved" in body_low
                    or "err_connection_refused" in body_low
                ):
                    unreachable = True

                if not _host_matches(page.url, target_url):
                    continue

                if (
                    "just a moment" in title_low
                    or "nur einen moment" in title_low
                    or "attention required" in title_low
                    or "checking your browser" in title_low
                ):
                    cf_markers.append(f"title:{info.get('title')}")
                if info.get("cfChallengeEl"):
                    cf_markers.append("dom:#challenge-form/#challenge-running")
                if (
                    "challenges.cloudflare.com" in html_low
                    or "/cdn-cgi/challenge-platform" in html_low
                    or "_cf_chl_opt" in html_low
                ):
                    cf_markers.append("html:challenges.cloudflare.com")
                if (
                    "verify you are human" in body_low
                    or "checking your browser" in body_low
                    or "sicherheitsüberprüfung" in body_low
                    or "dieser sicherheitsservice" in body_low
                    or "sie kein bot sind" in body_low
                ):
                    cf_markers.append("body:cf_challenge_text")

                if info.get("mageCartRaw") is not None:
                    try:
                        parsed_mage = json.loads(info["mageCartRaw"])
                        cart_obj = _normalize_cart_payload(
                            {"found": True, "cart": parsed_mage.get("cart") if isinstance(parsed_mage, dict) else None}
                        )
                    except Exception:
                        cart_obj = _normalize_cart_payload({"found": True, "cart": None})
                    if cart_obj["in_cart"] or not best_cart["found"]:
                        best_cart = cart_obj
                    detected_platforms.append("magento")

                if (
                    "mage/cookies" in html_low
                    or "magento_" in html_low
                    or 'name="form_key"' in html_low
                    or "checkout/cart" in html_low
                ):
                    detected_platforms.append("magento")

                if (
                    info.get("hasShopifyGlobal")
                    or "/cart.js" in html_low
                    or "powered by shopify" in html_low
                    or any(k.startswith("shopify:") for k in ls_keys)
                ):
                    detected_platforms.append("shopify")

                if (
                    "/wp-content/" in html_low
                    or "/wp-json/" in html_low
                    or "woocommerce" in html_low
                ):
                    detected_platforms.append("woocommerce")

                if info.get("hasShopwareGlobal") or "shopware" in html_low or "sw-cms" in html_low:
                    detected_platforms.append("shopware")

                if "jtl-" in html_low or "jtl_token" in html_low:
                    detected_platforms.append("jtl")

            if cf_cookies and not best_cart["in_cart"]:
                for cname in set(cf_cookies):
                    cf_markers.append(f"cookie:{cname}")

            report["cart"] = best_cart
            report["cloudflare_markers"] = sorted(set(cf_markers))
            report["cloudflare"] = bool(cf_markers) and not best_cart["in_cart"]
            report["unreachable"] = unreachable and not best_cart["in_cart"] and not report["cloudflare"]

            if best_cart["found"] or "magento" in detected_platforms:
                report["platform"] = "magento"
            elif detected_platforms:
                report["platform"] = detected_platforms[0]
        finally:
            await cdp_browser.close()

    return report


async def capture_checkout_screenshot(
    cdp_url: str,
    target_url: str,
    screenshot_dir: Path,
    index: int,
) -> Optional[str]:
    checkout_re = re.compile(r"(checkout|onepage|kasse|cassa)", re.IGNORECASE)
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    domain = _extract_host(target_url) or f"site_{index}"
    safe_domain = re.sub(r"[^a-zA-Z0-9._-]", "_", domain)
    out_path = screenshot_dir / f"{index:02d}_{safe_domain}.png"

    async with async_playwright() as p:
        cdp_browser = await p.chromium.connect_over_cdp(cdp_url)
        try:
            matching_pages: List[Page] = []
            all_pages: List[Page] = []
            for ctx in cdp_browser.contexts:
                for page in ctx.pages:
                    all_pages.append(page)
                    if _host_matches(page.url, target_url):
                        matching_pages.append(page)

            chosen: Optional[Page] = None
            for page in reversed(matching_pages):
                if checkout_re.search(page.url):
                    chosen = page
                    break
            if chosen is None and matching_pages:
                chosen = matching_pages[-1]
            if chosen is None:
                for page in reversed(all_pages):
                    if checkout_re.search(page.url):
                        chosen = page
                        break

            if chosen is None:
                return None

            await chosen.bring_to_front()
            await chosen.wait_for_timeout(500)
            await chosen.screenshot(path=str(out_path), full_page=False)
            return str(out_path)
        finally:
            await cdp_browser.close()


tools = Tools()


@tools.action(
    "Verify the Magento shopping cart. Reads the 'mage-cache-storage' key from the "
    "page's localStorage and reports whether an item is actually in the cart. Call this "
    "after clicking 'Add to Cart' to confirm the item landed in the cart. Returns JSON "
    "with 'in_cart', 'summary_count', 'items_count', 'subtotal' and 'skus'."
)
async def verify_magento_cart() -> str:
    result = await read_magento_cart_over_cdp(_CURRENT_CDP_URL, _CURRENT_TARGET_URL)
    return json.dumps(
        {
            "in_cart": result["in_cart"],
            "summary_count": result["summary_count"],
            "items_count": result["items_count"],
            "subtotal": result["subtotal"],
            "skus": result["skus"],
        }
    )


def build_task_prompt(url: str) -> str:
    return f"""Open {url} and complete the following e-commerce flow autonomously.
Do not assume anything about the page before looking at it. Follow these exact steps:

1. Detect & inspect:
   - First determine the shop platform (Magento vs Shopify / WooCommerce / Shopware / JTL / other) and whether Cloudflare or another anti-bot wall is blocking the site ("Just a moment...", "Nur einen Moment...", "Attention Required", CAPTCHA interstitial, __cf_bm challenge, HTTP 403).
   - If Cloudflare or a hard CAPTCHA blocks you, immediately report "blocked by Cloudflare" and finish — do NOT retry endlessly.
   - If the page fails to load (e.g. ERR_CONNECTION_TIMED_OUT, ERR_NAME_NOT_RESOLVED, "This site can't be reached", or HTTP 5xx), immediately report "site unreachable" and finish — do NOT retry endlessly.
   - Determine what kind of page you landed on (homepage, category grid, product page, search/CMS/cart/error page).

2. Overlays:
   - Dismiss any cookie banners, consent managers (Usercentrics, CookieFirst, eRecht24, Cookiebot, etc.), newsletter popups, age/region gates, or chat widgets that may cover buttons.
   - Prefer "Accept all" / "Alle akzeptieren" / "Alles akzeptieren" (any dismissal method is fine).
   - Re-check for overlays after every page navigation. A hard login wall or unsolvable CAPTCHA is a reported blocker.

3. Add to cart:
   - If you are on a homepage or category/listing page, open an available in-stock product first.
   - On a product page, select any required options (size, color, variant, etc.) if needed and click "Add to Cart" / "In den Warenkorb".

4. Verify:
   - After clicking Add to Cart and waiting briefly for the request to finish, call verify_magento_cart as a tool / function call, NOT as Python code.
   - Only continue to checkout after verify_magento_cart returns in_cart: true.
   - If the platform is NOT Magento, verify_magento_cart will legitimately return in_cart: false (there is no mage-cache-storage) — report the detected platform honestly and finish instead of fabricating a Magento cart.

5. Checkout:
   - Open the cart / minicart, click "Proceed to Checkout" / "Zur Kasse" / "Checkout" / "Kasse".
   - Reach the step that shows the delivery / shipping address form (email, name, street, ZIP, city, country, phone).
   - Do NOT fill the form. Scroll it into view, leave the browser on that checkout page, and finish with a summary of the detected platform, cart status, and final URL.
"""


def resolve_llm(provider: str, model: Optional[str], api_key: Optional[str]) -> Tuple[str, str]:
    prov = (provider or "auto").lower().strip()
    if prov == "auto":
        if api_key or os.environ.get("DEEPSEEK_API_KEY"):
            prov = "deepseek"
        elif os.environ.get("OPENAI_API_KEY"):
            prov = "openai"
        elif os.environ.get("ANTHROPIC_API_KEY"):
            prov = "anthropic"
        elif os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"):
            prov = "google"
        else:
            raise RuntimeError("No LLM API key found. Set DEEPSEEK_API_KEY or pass --api-key.")

    if api_key:
        env_map = {
            "deepseek": "DEEPSEEK_API_KEY",
            "openai": "OPENAI_API_KEY",
            "anthropic": "ANTHROPIC_API_KEY",
            "google": "GOOGLE_API_KEY",
        }
        if prov in env_map:
            os.environ[env_map[prov]] = api_key

    default_models = {
        "deepseek": os.environ.get("DEEPSEEK_MODEL") or "deepseek-chat",
        "openai": "gpt-4o-mini",
        "anthropic": "claude-3-5-sonnet-latest",
        "google": "gemini-2.5-flash",
    }
    chosen_model = model or default_models.get(prov, "deepseek-chat")
    if ":" in chosen_model:
        return prov, chosen_model
    prefix = "google-gla" if prov == "google" else prov
    return prov, f"{prefix}:{chosen_model}"


def infer_platform_from_text(text: str) -> Optional[str]:
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            raw_plat = str(parsed.get("platform") or parsed.get("platform_detected") or "").lower()
            for name in ("magento", "shopify", "woocommerce", "shopware", "jtl"):
                if name in raw_plat:
                    return name
            return None
    except Exception:
        pass

    cleaned = text.lower().replace("verify_magento_cart", "").replace("mage-cache-storage", "")
    for name in ("shopify", "woocommerce", "shopware", "jtl", "magento"):
        if name in cleaned:
            return name
    return None


async def run_all(args: argparse.Namespace) -> List[Dict[str, Any]]:
    global _CURRENT_CDP_URL, _CURRENT_TARGET_URL

    urls = load_urls(Path(args.urls))
    if not urls:
        print("No URLs found in input file.")
        return []

    provider, llm_str = resolve_llm(args.llm, args.model, args.api_key)
    use_vision = args.vision if args.vision is not None else (provider != "deepseek")

    port = find_free_port(args.cdp_port)
    temp_profile: Optional[str] = None
    if args.profile_dir:
        user_data_dir = str(Path(args.profile_dir).resolve())
        Path(user_data_dir).mkdir(parents=True, exist_ok=True)
    else:
        temp_profile = tempfile.mkdtemp(prefix="magento_cdp_")
        user_data_dir = temp_profile

    chromium_args = [
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        "--disable-blink-features=AutomationControlled",
        "--no-first-run",
        "--no-default-browser-check",
    ]

    launch_kwargs: Dict[str, Any] = {
        "user_data_dir": user_data_dir,
        "headless": args.headless,
        "args": chromium_args,
        "viewport": {"width": 1280, "height": 800},
        "user_agent": args.user_agent or DEFAULT_USER_AGENT,
        "locale": "de-DE",
    }
    if args.channel:
        launch_kwargs["channel"] = args.channel
    if args.executable_path:
        launch_kwargs["executable_path"] = args.executable_path
    proxy_cfg = parse_proxy(args.proxy)
    if proxy_cfg:
        launch_kwargs["proxy"] = proxy_cfg

    results: List[Dict[str, Any]] = []
    screenshot_dir = Path(args.screenshot_dir)

    pw = await async_playwright().start()
    context = None
    bu_browser: Optional[Browser] = None

    try:
        context = await pw.chromium.launch_persistent_context(**launch_kwargs)
        if args.stealth_js:
            await context.add_init_script(STEALTH_INIT_SCRIPT)
        if args.cookies:
            cookies_data = json.loads(Path(args.cookies).read_text(encoding="utf-8"))
            if isinstance(cookies_data, list) and cookies_data:
                await context.add_cookies(cookies_data)

        cdp_url = wait_for_cdp(port)
        _CURRENT_CDP_URL = cdp_url
        bu_browser = Browser(cdp_url=cdp_url, keep_alive=True)

        for idx, url in enumerate(urls, start=1):
            print(f"\n[{idx}/{len(urls)}] Processing: {url} (llm={llm_str}, use_vision={use_vision})")
            _CURRENT_TARGET_URL = url

            agent_status = "unknown"
            agent_success = False
            agent_error: Optional[str] = None
            final_text: Optional[str] = None

            try:
                agent = Agent(
                    task=build_task_prompt(url),
                    llm=llm_str,
                    browser=bu_browser,
                    tools=tools,
                    use_vision=use_vision,
                )
                history = await agent.run(max_steps=args.max_steps, timeout=args.timeout)
                is_done = history.is_done() if callable(getattr(history, "is_done", None)) else False
                agent_status = "done" if is_done else "incomplete"
                agent_success = bool(
                    history.is_successful()
                    if callable(getattr(history, "is_successful", None))
                    else getattr(history, "success", False)
                )
                errs = history.errors() if callable(getattr(history, "errors", None)) else []
                agent_error = "; ".join(str(e) for e in errs if e) if errs else None
                final_text = history.final_result() if callable(getattr(history, "final_result", None)) else None
            except Exception as exc:
                agent_status = "error"
                agent_error = str(exc)
                print(f"  Agent error for {url}: {exc}")

            ground = await inspect_site_ground_truth(cdp_url, url)
            cart = ground["cart"]
            cf_detected = ground["cloudflare"]
            if not cf_detected and final_text and not cart["in_cart"]:
                low_final = final_text.lower()
                if "blocked by cloudflare" in low_final or (
                    "cloudflare" in low_final and "blocked" in low_final
                ):
                    cf_detected = True

            unreachable = ground["unreachable"]
            if not unreachable and final_text and not cart["in_cart"] and not cf_detected:
                low_final = final_text.lower()
                if "site unreachable" in low_final or "err_connection_timed_out" in low_final:
                    unreachable = True

            platform = ground["platform"]
            if platform == "unknown" and not cf_detected and not unreachable and final_text:
                platform = infer_platform_from_text(final_text) or "unknown"

            screenshot_path: Optional[str] = None
            if cart["in_cart"]:
                status = "ok"
                screenshot_path = await capture_checkout_screenshot(cdp_url, url, screenshot_dir, idx)
            elif cf_detected:
                status = "blocked_cloudflare"
            elif unreachable:
                status = "unreachable"
            elif platform not in ("unknown", "magento"):
                status = "platform_mismatch"
            elif agent_error:
                status = "error"
            else:
                status = "cart_not_verified"

            record = {
                "url": url,
                "platform": platform,
                "cloudflare": cf_detected,
                "cloudflare_markers": ground["cloudflare_markers"],
                "status": status,
                "agent_status": agent_status,
                "agent_success": agent_success,
                "error": agent_error,
                "final_result": final_text,
                "cart": cart,
                "screenshot": screenshot_path,
            }
            results.append(record)
            print(
                f"  Result: status={status} | platform={platform} | "
                f"cloudflare={cf_detected} | in_cart={cart['in_cart']} | screenshot={screenshot_path}"
            )

            if args.stop_on_success and status == "ok":
                print("Stopping early due to --stop-on-success.")
                break

    finally:
        if bu_browser is not None:
            try:
                stop_fn = getattr(bu_browser, "stop", None) or getattr(bu_browser, "close", None)
                if callable(stop_fn):
                    res = stop_fn()
                    if inspect.isawaitable(res):
                        await res
            except Exception:
                pass
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        await pw.stop()
        if temp_profile:
            shutil.rmtree(temp_profile, ignore_errors=True)

    Path(args.output).write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved results to {args.output}")
    return results


def parse_args() -> argparse.Namespace:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=os.environ.get("MAGENTO_ENV_FILE", ".env"))
    pre_args, _ = pre.parse_known_args()
    if pre_args.env_file:
        load_dotenv(pre_args.env_file, override=False)

    parser = argparse.ArgumentParser(
        description="AI browser agent for Magento Add-to-Cart & Checkout screenshot via CDP"
    )
    parser.add_argument("--env-file", default=pre_args.env_file, help="Path to .env file")
    parser.add_argument("--urls", default=os.environ.get("MAGENTO_URLS", "urls.txt"), help="Input URLs file")
    parser.add_argument(
        "--llm",
        default=os.environ.get("MAGENTO_LLM", "auto"),
        choices=["auto", "deepseek", "openai", "anthropic", "google"],
        help="LLM provider",
    )
    parser.add_argument("--model", default=os.environ.get("MAGENTO_MODEL"), help="Model name")
    parser.add_argument("--api-key", default=os.environ.get("MAGENTO_API_KEY"), help="Override API key")
    parser.add_argument("--cdp-port", type=int, default=int(os.environ.get("MAGENTO_CDP_PORT", "9222")))
    parser.add_argument("--profile-dir", default=os.environ.get("MAGENTO_PROFILE_DIR"))
    parser.add_argument("--channel", default=os.environ.get("MAGENTO_CHANNEL"), help="chrome or msedge")
    parser.add_argument("--executable-path", default=os.environ.get("MAGENTO_EXECUTABLE_PATH"))
    parser.add_argument(
        "--headless",
        action="store_true",
        default=os.environ.get("MAGENTO_HEADLESS", "").lower() in ("1", "true", "yes"),
    )
    parser.add_argument("--proxy", default=os.environ.get("MAGENTO_PROXY"))
    parser.add_argument("--user-agent", default=os.environ.get("MAGENTO_USER_AGENT"))
    parser.add_argument("--cookies", default=os.environ.get("MAGENTO_COOKIES"))
    parser.add_argument(
        "--stealth-js",
        action=argparse.BooleanOptionalAction,
        default=os.environ.get("MAGENTO_STEALTH_JS", "true").lower() not in ("0", "false", "no"),
    )
    parser.add_argument(
        "--vision",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable/disable screenshots to LLM (defaults to disabled for deepseek)",
    )
    parser.add_argument("--max-steps", type=int, default=int(os.environ.get("MAGENTO_MAX_STEPS", "30")))
    parser.add_argument("--timeout", type=float, default=float(os.environ.get("MAGENTO_TIMEOUT", "300")))
    parser.add_argument("--stop-on-success", action="store_true")
    parser.add_argument("--screenshot-dir", default=os.environ.get("MAGENTO_SCREENSHOT_DIR", "checkout_screenshots"))
    parser.add_argument("--output", default=os.environ.get("MAGENTO_OUTPUT", "results.json"))
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        asyncio.run(run_all(args))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"Fatal error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())