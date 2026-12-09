from decimal import Decimal
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://shopwright:shopwright@localhost:5432/shopwright"
    redis_url: str = "redis://localhost:6379/0"

    app_url: str = "http://localhost:8000"
    # Origins allowed to call the API from a browser (widget on storefronts, dashboard).
    # Auth is a bearer token, never a cookie, so "*" does not expose sessions.
    cors_origins: str = "*"

    shopify_api_key: str = ""
    shopify_api_secret: str = ""
    shopify_scopes: str = "read_products,read_content,read_orders,write_orders"
    # Signs the state that ties a WooCommerce key request to one store (any long random string).
    woocommerce_connect_secret: str = ""

    # Fernet key encrypting store access tokens at rest (see .env.example).
    token_encryption_key: str = ""

    # Embeddings (Voyage AI). Without a key, a local hashing embedder is used.
    voyage_api_key: str = ""
    embedding_model: str = "voyage-3.5"

    anthropic_api_key: str = ""
    # Signs short-lived widget tokens that bind a chat session to one store.
    widget_token_secret: str = ""
    agent_model: str = "claude-sonnet-5-5"
    # USD per million tokens for the agent model, used by the dashboard's cost overview.
    # Set these from Anthropic's current pricing page; at 0 the dashboard shows tokens only.
    agent_input_usd_per_mtok: Decimal = Decimal("0")
    agent_output_usd_per_mtok: Decimal = Decimal("0")
    # Abuse and spend limits; 0 turns a limit off. Over either one, the chat endpoint hands
    # the shopper to a person without calling the model. The monthly cap needs the prices above.
    conversation_token_budget: int = 0
    tenant_monthly_cost_cap_usd: Decimal = Decimal("0")
    # verify_customer attempts allowed per client address and store in a rolling window, across
    # conversations (each conversation also allows only three); 0 turns it off. The address is
    # the TCP peer, or the one uvicorn's --proxy-headers takes from X-Forwarded-For, which it
    # trusts only from FORWARDED_ALLOW_IPS. Set that to your load balancer's address.
    verify_attempts_per_ip: int = 20
    verify_ip_window_seconds: int = 3600
    # How long a chat turn holds its conversation (seconds). A second message meanwhile gets 409
    # conversation_busy. A turn that crashed blocks its conversation at most this long; a turn
    # that runs longer still saves unless a newer message took the conversation over.
    chat_turn_lease_seconds: int = 180


@lru_cache
def get_settings() -> Settings:
    return Settings()
