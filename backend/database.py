
import os
import psycopg
from dotenv import load_dotenv

# Load environment variables from .env
load_dotenv()

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": int(os.getenv("DB_PORT", "5432")),
    "dbname": os.getenv("DB_NAME"),
    "user": os.getenv("DB_USER"),
    "password": os.getenv("DB_PASSWORD"),
}


def get_connection():
    if not all(DB_CONFIG.values()):
        raise ValueError("Database configuration is incomplete. Check .env")

    return psycopg.connect(**DB_CONFIG)


if __name__ == "__main__":
    try:
        with get_connection() as connection:
            print("SOLOMON database connected successfully!")

    except Exception as error:
        print(f"Database connection failed: {error}")
