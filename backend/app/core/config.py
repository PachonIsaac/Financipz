from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# Absolute path, so the settings load no matter which directory the process starts from.
ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


DEFAULT_GMAIL_SENDERS = (
    "alertasynotificaciones@ayn.notificacionesbancolombia.com,alertasynotificaciones@an.notificacionesbancolombia.com,"
    "no-reply@uala.com.co"
)


class Settings(BaseSettings):
    """Application settings loaded from environment variables or backend/.env."""

    model_config = SettingsConfigDict(env_file=ENV_FILE, extra="ignore")

    app_name: str = "financipz"
    database_url: str = ""
    supabase_url: str = ""
    allowed_origins: str = "http://localhost:5173"
    # Who may use the API: comma-separated user IDs (the `sub` claim) and/or emails. At least one
    # of the two must be set, otherwise every protected route refuses to answer.
    allowed_user_ids: str = ""
    allowed_user_emails: str = ""
    # Fernet key (urlsafe base64, 32 bytes) that encrypts third-party credentials stored in the database.
    encryption_key: str = ""
    # Refresh exchange rates and balances in the background when the process starts, if they are stale.
    refresh_on_startup: bool = False
    # Shortest time between two refreshes; a request in that window gets the previous result.
    refresh_min_interval_seconds: int = 300
    # Serve the interactive API docs and the OpenAPI schema.
    docs_enabled: bool = True
    # Base URL (ending in /api/v1) of another deployment of this API that reads the exchange for this one.
    # The exchange refuses requests from some countries, so the deployment that talks to it must run
    # elsewhere. Empty: this process talks to the exchange itself.
    binance_sync_url: str = ""
    # Reading the mailbox (read-only, OAuth). The redirect address is this API's own callback, registered with
    # the provider; the app address is where the person lands after allowing access.
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = ""
    app_url: str = "http://localhost:5173/"
    # Comma-separated addresses the notifications come from: the bank's, and the wallet's.
    gmail_senders: str = DEFAULT_GMAIL_SENDERS
    # How far back the first read goes, in days before today. 0: from the start of today (Colombian time), so
    # connecting never pulls in an old backlog.
    gmail_first_sync_days: int = 0

    # The assistant: a language model that runs on this machine and answers questions about the finances. It reads
    # through its own database role, which can only select from the views of the `llm` schema (see the migration).
    # Without `llm_database_url` the assistant is off.
    llm_database_url: str = ""
    ollama_url: str = "http://127.0.0.1:11434"
    llm_model: str = "qwen3:14b"

    @property
    def origins(self) -> list[str]:
        return split_csv(self.allowed_origins)

    @property
    def senders(self) -> list[str]:
        # An empty value (a template line left blank) must not mean "any sender": the mailbox would be read in full
        # and the bank's own notices would be dropped as strangers.
        return split_csv(self.gmail_senders) or split_csv(DEFAULT_GMAIL_SENDERS)

    @property
    def allowed_users(self) -> set[str]:
        return set(split_csv(self.allowed_user_ids))

    @property
    def allowed_emails(self) -> set[str]:
        return {email.lower() for email in split_csv(self.allowed_user_emails)}


def split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def get_settings() -> Settings:
    return Settings()
