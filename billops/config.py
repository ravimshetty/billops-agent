"""All settings, read from environment variables or .env."""
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent

AGENT_PORTS = {
    "triage": 8101,
    "knowledge": 8102,
    "impact": 8103,
    "diagnosis": 8104,
    "remediation": 8105,
    "verification": 8106,
    "evaluator": 8107,
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    billops_env: str = "dev"
    database_url: str = f"sqlite:///{(ROOT / 'data' / 'billops.db').as_posix()}"
    # Optional least-privilege logins (deploy/postgres-roles.sql). Default: database_url.
    agent_database_url: str = ""        # read-only, used by six agents
    remediation_database_url: str = ""  # may change billing tables, nothing else
    secrets_dir: Path = ROOT / ".secrets"

    llm_provider: str = "offline"  # offline | openai | anthropic
    llm_model: str = ""
    llm_api_key: str = ""
    llm_base_url: str = ""
    llm_timeout_s: float = 45

    auto_threshold: float = 0.85
    approval_threshold: float = 0.70
    quality_threshold: float = 0.60  # evaluator score below this blocks auto-fix
    review_sample_rate: float = 0.10

    gateway_host: str = "127.0.0.1"
    gateway_port: int = 8000
    agent_bind_host: str = "127.0.0.1"
    # Where the gateway finds agents. "{name}" lets Docker use service names.
    agent_url_template: str = "http://127.0.0.1:{port}"
    cookie_secure: bool = False  # set true behind HTTPS

    def agent_url(self, name: str) -> str:
        return self.agent_url_template.format(name=name, port=AGENT_PORTS[name])


settings = Settings()
