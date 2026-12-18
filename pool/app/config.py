from functools import lru_cache

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    pool_public_url: str
    pool_secret_key: str
    # Fernet key sealing refresh tokens at rest (see crypto.generate_key()).
    pool_token_key: str
    discord_client_id: str
    discord_client_secret: str

    pool_db_path: str = "/data/pool.db"

    # Donor-facing site and the node-facing API listen separately.
    pool_bind_host: str = "127.0.0.1"
    pool_port: int = 8090
    pool_node_bind_host: str = "127.0.0.1"
    pool_node_port: int = 8091

    pool_cookie_secure: bool = True

    pool_lease_hours: float = 6
    pool_heartbeat_seconds: int = 60
    pool_expired_lease_rest_seconds: int = 600
    pool_check_interval_hours: float = 12
    pool_strikes: int = 3
    pool_strike_window_hours: float = 24
    pool_rest_hours: float = 24
    pool_max_accounts_per_donor: int = 3

    # Optional outbound proxy for every call to Google. With
    # pool_require_proxy set, no client is built unless a proxy host is set.
    pool_proxy_host: str = ""
    pool_proxy_port: int = 0
    pool_proxy_user: str = ""
    pool_proxy_password: str = ""
    pool_require_proxy: bool = False

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


@lru_cache
def get_settings() -> Settings:
    return Settings()
