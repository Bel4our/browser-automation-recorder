import os

import psycopg2


def get_connection():
    return psycopg2.connect(
        host=os.environ.get("DB_HOST", "localhost"),
        port=int(os.environ.get("DB_PORT", "5432")),
        dbname=os.environ.get("DB_NAME", "videos"),
        user=os.environ.get("DB_USER", "video_user"),
        password=os.environ.get("DB_PASSWORD", "video_pass"),
    )
