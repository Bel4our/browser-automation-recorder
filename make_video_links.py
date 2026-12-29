import argparse
import hmac
import os
from contextlib import closing
from urllib.parse import urlsplit

from dotenv import load_dotenv

from database import get_connection


def generate_links(conn, secret, base_url, company=None, force=False):
    links = []
    with conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.id
            FROM companies c JOIN videos v USING (company_name)
            WHERE (%s OR c.link_token IS NULL)
              AND (%s IS NULL OR c.company_name = %s)
            ORDER BY c.id
            FOR UPDATE OF c
            """,
            (force, company, company),
        )
        for (company_id,) in cur.fetchall():
            token = hmac.digest(secret.encode(), str(company_id).encode(), "sha256").hex()
            cur.execute(
                "UPDATE companies SET link_token = %s WHERE id = %s",
                (token, company_id),
            )
            links.append(f"{base_url.rstrip('/')}/watch?id={token}")
    return links


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description="Create shareable links for companies with an uploaded video.")
    parser.add_argument("--company", help="Exact company name")
    parser.add_argument("--base-url", default=os.getenv("VIDEO_BASE_URL", "http://localhost:8000"))
    parser.add_argument("--force", action="store_true", help="Regenerate existing links")
    args = parser.parse_args()
    secret = os.getenv("VIDEO_LINK_SECRET")
    if not secret or not secret.strip():
        parser.error("Set VIDEO_LINK_SECRET in the environment or .env")
    url = urlsplit(args.base_url)
    if url.scheme not in ("http", "https") or not url.hostname or url.query or url.fragment:
        parser.error("Expected an HTTP(S) base URL without a query or fragment")

    with closing(get_connection()) as conn:
        links = generate_links(conn, secret, args.base_url, args.company, args.force)
    for link in links:
        print(link)


if __name__ == "__main__":
    main()
