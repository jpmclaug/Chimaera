import os
from datetime import timedelta
from dotenv import load_dotenv

load_dotenv()


class Config:
    """Application configuration for Chimera MTG Market Tracker."""

    SECRET_KEY = os.getenv("SECRET_KEY", "chimera-dev-secret-key-mtg")
    PERMANENT_SESSION_LIFETIME = timedelta(days=30)
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"


    # Neon Postgres connection string (e.g. postgresql://... or postgresql+psycopg://...)
    # Standardize scheme and ensure driver compatibility (psycopg v3 vs psycopg2)
    db_url = os.getenv("DATABASE_URL")
    if db_url:
        db_url = db_url.strip()
        if db_url.startswith("postgres://"):
            db_url = db_url.replace("postgres://", "postgresql://", 1)
        elif db_url.startswith("postgres+"):
            db_url = db_url.replace("postgres+", "postgresql+", 1)

        # Check driver availability and automatically adapt dialect
        if db_url.startswith("postgresql+psycopg://"):
            try:
                import psycopg  # noqa: F401
            except ImportError:
                try:
                    import psycopg2  # noqa: F401
                    db_url = db_url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
                except ImportError:
                    pass
        elif db_url.startswith("postgresql+psycopg2://"):
            try:
                import psycopg2  # noqa: F401
            except ImportError:
                try:
                    import psycopg  # noqa: F401
                    db_url = db_url.replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)
                except ImportError:
                    pass
        elif db_url.startswith("postgresql://") and not db_url.startswith("postgresql+"):
            try:
                import psycopg2  # noqa: F401
            except ImportError:
                try:
                    import psycopg  # noqa: F401
                    db_url = db_url.replace("postgresql://", "postgresql+psycopg://", 1)
                except ImportError:
                    pass

    # Fallback to local SQLite if DATABASE_URL is not set
    SQLALCHEMY_DATABASE_URI = db_url if db_url else "sqlite:///chimera.db"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    MAX_CONTENT_LENGTH = 32 * 1024 * 1024  # 32 MB upload limit for large MTG collection CSVs

    # Engine options for Neon Serverless auto-suspend & connection longevity
    # SQLite memory/single connections are handled gracefully as well
    if SQLALCHEMY_DATABASE_URI.startswith("sqlite"):
        SQLALCHEMY_ENGINE_OPTIONS = {
            "pool_pre_ping": True,
        }
    else:
        SQLALCHEMY_ENGINE_OPTIONS = {
            "pool_pre_ping": True,
            "pool_recycle": 300,
            "pool_size": int(os.getenv("DB_POOL_SIZE", 2)),
            "max_overflow": int(os.getenv("DB_MAX_OVERFLOW", 3)),
        }

    RUN_DB_MIGRATIONS_ON_BOOT = os.getenv("RUN_DB_MIGRATIONS_ON_BOOT", "true").strip().lower() in ("true", "1", "yes")
    AUTO_RESUME_ENRICHMENT_ON_BOOT = os.getenv("AUTO_RESUME_ENRICHMENT_ON_BOOT", "false").strip().lower() in ("true", "1", "yes")

    # Notifications & Background Job Settings
    PORT = int(os.getenv("PORT", 5050))
    DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    DISCORD_TEST_WEBHOOK_URL = os.getenv("DISCORD_TEST_WEBHOOK_URL", "").strip()
    try:
        POLL_INTERVAL_HOURS = float(os.getenv("POLL_INTERVAL_HOURS", 6))
    except (ValueError, TypeError):
        POLL_INTERVAL_HOURS = 6.0

    # eBay Optional Credentials
    EBAY_APP_ID = os.getenv("EBAY_APP_ID", "").strip()
    EBAY_CLIENT_ID = os.getenv("EBAY_CLIENT_ID", "").strip()
    EBAY_CLIENT_SECRET = os.getenv("EBAY_CLIENT_SECRET", "").strip()

    # Google OAuth 2.0 (Gmail Login)
    GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "jpmclaug@gmail.com").strip().lower()
    APP_BASE_URL = os.getenv("APP_BASE_URL", "").rstrip("/")

    # Google Drive Picker (reuses VaultSwap's OAuth client / API key / project)
    GOOGLE_PICKER_CLIENT_ID = os.getenv("GOOGLE_PICKER_CLIENT_ID", "").strip()
    GOOGLE_PICKER_API_KEY = os.getenv("GOOGLE_PICKER_API_KEY", "").strip()
    GOOGLE_PICKER_APP_ID = os.getenv("GOOGLE_PICKER_APP_ID", "").strip()

    # MicroCenter Charlotte Store Surveillance Configuration
    MICROCENTER_STORE_ID = os.getenv("MICROCENTER_STORE_ID", "175").strip()
    MICROCENTER_STORE_NAME = os.getenv("MICROCENTER_STORE_NAME", "Charlotte").strip()

    # Google Gemini AI Commander Deck Analyzer Configuration
    GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
    GEMINI_DEFAULT_MODEL = os.getenv("GEMINI_DEFAULT_MODEL", "gemini-4-hydrogen").strip()

    # Chimera Remote MCP Server Configuration (Google Gemini Connected Apps / Mobile)
    CHIMERA_API_KEY = os.getenv("CHIMERA_API_KEY", "").strip()
    MCP_ENABLED = os.getenv("MCP_ENABLED", "true").strip().lower() in ("true", "1", "yes")

    # Gmail IMAP Auto-Fetch for TCGplayer Order Confirmation Emails
    GMAIL_IMAP_EMAIL = os.getenv("GMAIL_IMAP_EMAIL", "").strip()
    GMAIL_IMAP_APP_PASSWORD = os.getenv("GMAIL_IMAP_APP_PASSWORD", "").strip()

    # Multi-Retailer Sealed Surveillance (Shopify Global Catalog / Shop app)
    UCP_AGENT_PROFILE_URL = os.getenv("UCP_AGENT_PROFILE_URL", "").strip() or (
        f"{APP_BASE_URL}/.well-known/ucp/agent-profile.json" if APP_BASE_URL else ""
    )
    SHOPIFY_CATALOG_CLIENT_ID = os.getenv("SHOPIFY_CATALOG_CLIENT_ID", "").strip()
    SHOPIFY_CATALOG_CLIENT_SECRET = os.getenv("SHOPIFY_CATALOG_CLIENT_SECRET", "").strip()
    try:
        SEALED_MIN_MARKET_RATIO = float(os.getenv("SEALED_MIN_MARKET_RATIO", "0.55"))
    except (ValueError, TypeError):
        SEALED_MIN_MARKET_RATIO = 0.55

    try:
        SINGLES_SHOPIFY_MIN_VALUE = float(os.getenv("SINGLES_SHOPIFY_MIN_VALUE", "15.0"))
    except (ValueError, TypeError):
        SINGLES_SHOPIFY_MIN_VALUE = 15.0


