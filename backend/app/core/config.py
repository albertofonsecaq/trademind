from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Literal, List


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Logging: the application's own lines print at this level and above (#84).
    # Third-party libraries stay at WARNING. A value outside these four fails
    # at start-up, naming the setting.
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # trademind_app reads and writes rows and owns nothing, so these
    # credentials cannot drop a table or the database (#59). Migrations are
    # the only thing that connects as the owner, via alembic's own URL.
    DATABASE_URL: str = "postgresql+asyncpg://trademind_app:trademind@localhost:5432/trademind"
    DATABASE_URL_SYNC: str = "postgresql+psycopg2://trademind_owner:trademind@localhost:5432/trademind"

    SECRET_KEY: str = "dev-secret-key-change-in-production"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    CORS_ORIGINS: List[str] = ["http://localhost:5173"]

    DEFAULT_TOPIC_SCOPE: str = (
        "stock trading, equities, market analysis, trading strategies, "
        "technical analysis, chart patterns, options trading"
    )

    # Phase 2: LLM
    ANTHROPIC_API_KEY: str = ""
    RELEVANCE_MODEL: str = "claude-haiku-4-5-20251001"
    DISTILLATION_MODEL: str = "claude-sonnet-4-6"
    SYNTHESIS_MODEL: str = "claude-sonnet-4-6"

    # Phase 2: Embeddings
    EMBEDDING_MODEL: str = "intfloat/multilingual-e5-base"
    EMBEDDING_DIM: int = 768

    # Phase 6: Validation
    # Market data: yfinance used by default (no key needed). Set POLYGON_API_KEY for better rate limits.
    POLYGON_API_KEY: str = ""
    VALIDATION_WINDOW_DAYS: int = 30   # days after signal to check target/stop
    VALIDATION_DECAY_HALF_LIFE_DAYS: int = 180  # recency-weighting half-life (6 months)

    # Phase 3: YouTube
    YOUTUBE_API_KEY: str = ""
    # Whisper fallback via OpenAI API (optional — videos without captions are skipped if unset)
    OPENAI_API_KEY: str = ""
    WHISPER_MODEL: str = "whisper-1"
    # Max seconds per transcript chunk (≈5 min); increase for longer-form analysis
    YOUTUBE_CHUNK_SECONDS: int = 300
    # How long YouTube is left alone after the first refusal of a block (#125).
    # Each further refusal met while we were only just let back in doubles it,
    # up to the ceiling; a request YouTube answers returns it to this (#140).
    YOUTUBE_REFUSAL_COOLDOWN_MINUTES: int = 60
    YOUTUBE_REFUSAL_COOLDOWN_MAX_MINUTES: int = 1440  # a day: long blocks have lasted a week
    # Every transcript request to YouTube — captions, or audio for Whisper —
    # waits this long after the one before it, plus up to the jitter, across
    # every fetch in the process: a backfill arrives at a steady pace, not in a
    # burst (#151). One video per poll never notices it.
    YOUTUBE_REQUEST_GAP_SECONDS: float = 5.0
    YOUTUBE_REQUEST_JITTER_SECONDS: float = 3.0

    # Optional proxy every transcript request to YouTube goes through —
    # captions (#150), and the audio download for Whisper (#152) — for when
    # YouTube blocks this machine's address (ADR 0014). Empty: none, as before. It carries the proxy's credentials, so it is a secret: never
    # logged, never shown in a reason.
    YOUTUBE_PROXY_URL: SecretStr = SecretStr("")

    # Documents posted to a source: PDF and PowerPoint (#158). A file over
    # either cap fails with its reason, never truncated. A section is one
    # message through relevance and distillation, like a transcript chunk.
    DOCUMENT_MAX_BYTES: int = 100 * 1024 * 1024  # 100 MB, as for video
    DOCUMENT_MAX_PAGES: int = 300  # pages or slides: the cost ceiling
    DOCUMENT_PDF_SECTION_PAGES: int = 10
    DOCUMENT_PPTX_SECTION_SLIDES: int = 20

    # Phase 11: Stripe billing
    # Create a Product + Price in your Stripe Dashboard and paste the Price ID here.
    # The price should be recurring/monthly. Leave empty to disable Checkout.
    STRIPE_STANDARD_PRICE_ID: str = ""
    # Frontend URLs for Stripe redirect after Checkout/Portal
    FRONTEND_URL: str = "http://localhost:5173"

    # Phase 9: Alpaca paper trading
    # If unset, submit returns a 503 instructing the user to configure keys.
    ALPACA_API_KEY: str = ""
    ALPACA_SECRET_KEY: str = ""
    ALPACA_PAPER_BASE_URL: str = "https://paper-api.alpaca.markets"

    # Phase 11+
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""


settings = Settings()
