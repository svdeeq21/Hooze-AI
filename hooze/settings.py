"""Platform-level settings (one deployment serves many tenants).

Extracted from: pd config.py + savoury config.py. What changed:
  * Every per-client value (CLIENT_NAME, CLIENT_MIN_BUDGET_NAIRA, ORG_SLUG,
    ADMIN_WHATSAPP_NUMBER, EVOLUTION_INSTANCE_NAME, PAYSTACK_SECRET_KEY, ...)
    is GONE from the environment. Those live in the database, per tenant
    (channels / tenant_configs / encrypted credentials).
  * Only platform secrets remain here.
  * Nothing is required at import time (both old apps crashed on import if a
    key was missing, which makes tests need placeholder env vars).
    `assert_production_ready()` is called from the app factory instead.
"""
from __future__ import annotations
from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", case_sensitive=False, extra="ignore")

    app_env: str = "production"
    public_base_url: str = ""         # e.g. https://api.hooze.app — used to build per-channel webhook URLs
    log_level: str = "INFO"
    # durable inbound queue
    inbound_max_attempts: int = 5               # then the message is marked failed and an alert fires
    inbound_lease_seconds: int = 180            # a worker that dies mid-turn is recovered after this long
    inbound_recovery_interval_seconds: int = 30
    inbound_recovery_min_age_seconds: int = 20  # never steal a row the webhook's own task is about to process
    inbound_max_concurrency: int = 40           # chats processed at the same time in this process. Turns mostly WAIT (AI, database, WhatsApp
                                                # typing), so 40 costs little CPU; it is bounded by your AI provider's requests-per-minute limit.
                                                # Measured (scripts/load_sim.py): at 10, a burst of 100 messages left customers waiting 25-46 s.
    merge_quick_messages: bool = True           # answer a customer's rapid-fire messages together in one reply (needs migration 0010)
    event_retention_days: int = 30              # INFO log rows older than this are deleted hourly (warnings/errors: 3x as long)
    inbound_retention_days: int = 7
    message_retention_days: int = 0      # 0 = keep chat history forever. Set N to delete messages older than N days (and the summaries built from them). Decide with your lawyer.
    # alerts (all optional; with none configured, alerts are only logged)
    alert_whatsapp_numbers: str = ""            # comma-separated, digits with country code, e.g. 2348012345678
    alert_channel_id: str = ""                  # which WhatsApp number SENDS alerts (default: the first active one). Use a dedicated ops number.
    alert_email_to: str = ""                    # comma-separated
    alert_email_from: str = "Hooze Alerts <alerts@hoozeenterprises.com>"
    resend_api_key: str = ""
    alert_dedupe_minutes: int = 30
    maintenance_enabled: bool = True            # run the recovery/monitor loop inside this process
    channel_check_interval_seconds: int = 120
    reply_check_interval_seconds: int = 60   # taken-over chats where a customer waits past the agency's reply target (hooze/portal/reply_watch.py)
    webhook_allow_query_token: bool = False   # legacy ?token= form puts the secret in access logs; header (x-hooze-secret) only by default
    webhook_max_bytes: int = 5_000_000        # larger webhook bodies are refused (413) before they are parsed: memory/DoS ceiling
    max_inbound_chars: int = 4000             # longer customer messages are cut to this before the AI sees them (cost ceiling). 0 = no limit
    cors_allowed_origins: str = ""   # comma-separated browser origins allowed to call the API (the dashboard). Empty = no browser access.

    # Storage
    media_bucket: str = "media"          # Supabase Storage bucket for uploaded menu photos/videos (created public on first upload)
    media_max_image_mb: int = 15         # per uploaded photo (before resizing)
    media_max_video_mb: int = 16         # WhatsApp's own video limit
    media_cleanup_enabled: bool = True   # after each save, delete uploaded files no live menu item uses
    media_orphan_min_age_hours: int = 24 # ...but only once they are this old, so an upload still being placed on a menu item is never deleted
    media_image_max_px: int = 1600       # photos are shrunk to fit this on the longest side
    supabase_url: str = ""
    supabase_service_role_key: str = ""

    # LLM providers (platform-owned keys; per-tenant BYO keys are a Tier-B feature)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.8-flash"
    embedding_model: str = "gemini-embedding-2"   # GA. The old "gemini-embedding-2-preview" was shut down by Google on 10 Aug 2026
    embedding_dims: int = 768
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    llm_timeout_seconds: float = 20.0
    llm_provider_order: str = "groq,gemini"       # try providers in this order; put the one that is working best FIRST.
                                                  # Groq first since audit HZ-005: it answered 195 of 206 production calls; Gemini 11.
    llm_hedge_after_seconds: float = 2.5          # no answer yet after this long -> ask the next provider too, first good answer wins (0 = off)
    groq_reasoning_effort: str = ""               # "low" makes gpt-oss answer faster and stops it spending its whole token budget thinking ("" = don't send)
    llm_outage_attempts: int = 3                  # when EVERY provider fails: hold + retry this many times, then hand to a human
    channel_reemit_seconds: int = 1800            # a WhatsApp number that stays disconnected is re-reported at most this often
    llm_provider_cooldown_seconds: float = 30.0   # a provider that just failed is skipped this long (0 disables)
    llm_startup_check: bool = True                # at start-up, ask each configured model one tiny question; a failure alerts (never blocks boot)

    # Platform auth
    platform_admin_key: str = ""      # can create tenants / channels
    internal_cron_secret: str = ""    # protects /internal/*
    vault_master_key: str = ""        # Fernet key; encrypts per-tenant credentials at rest

    # Shared state (optional on a single worker, REQUIRED on >1 worker)
    upstash_redis_rest_url: str = ""
    upstash_redis_rest_token: str = ""

    # Global kill switches (flip in env, no deploy) — pd's follow_up_engine_enabled, now platform-wide
    nudges_globally_enabled: bool = True
    weekly_report_enabled: bool = True     # Monday-morning results message to each client's staff numbers (sent by the /internal/tick sweep)

    # Runtime defaults (a tenant's RuntimeConfig can override the ones that make sense)
    history_window: int = 24
    summary_interval: int = 5
    typing_delay_min: float = 1.0
    typing_delay_max: float = 2.5

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    def assert_production_ready(self) -> None:
        missing = [k for k in ("supabase_url", "supabase_service_role_key", "gemini_api_key",
                               "platform_admin_key", "internal_cron_secret", "vault_master_key")
                   if not getattr(self, k)]
        if missing:
            raise RuntimeError(f"Missing required settings: {', '.join(missing)}")
        # The platform key can read and change EVERY client; the cron secret can trigger sends. A short value can be guessed.
        weak = [k for k in ("platform_admin_key", "internal_cron_secret") if len(getattr(self, k)) < 32]
        if weak:
            raise RuntimeError(f"These settings are too short to be safe (use 32+ random characters, e.g. "
                               f"python -c \"import secrets; print(secrets.token_urlsafe(48))\"): {', '.join(weak)}")
        if self.platform_admin_key == self.internal_cron_secret:
            raise RuntimeError("PLATFORM_ADMIN_KEY and INTERNAL_CRON_SECRET must be different values.")
        try:
            from cryptography.fernet import Fernet
            Fernet(self.vault_master_key.encode())
        except Exception:
            raise RuntimeError("VAULT_MASTER_KEY is not a valid key. Generate one with: "
                               "python -c \"from hooze.security import Vault; print(Vault.generate_key())\"")


@lru_cache
def get_settings() -> Settings:
    return Settings()
