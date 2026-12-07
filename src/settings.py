from dataclasses import dataclass
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
BIN_DIR = DATA_DIR / "bin"
LOGS_DIR = DATA_DIR / "logs"
KEYS_DIR = DATA_DIR / "keys"
DEFAULT_ENV_PATH = BASE_DIR / ".env"


def load_dotenv(env_path: Path = DEFAULT_ENV_PATH, override: bool = False) -> dict[str, str]:
    """Load key=value pairs from a .env file into os.environ using stdlib only."""
    loaded: dict[str, str] = {}
    if not env_path.is_file():
        return loaded

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()

        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]

        loaded[key] = value
        if override or key not in os.environ:
            os.environ[key] = value

    return loaded


@dataclass(frozen=True)
class Settings:
    # Cloudflare
    cloudflare_api_token: str
    cloudflare_zone_id: str
    cloudflare_domain: str

    # Linode
    linode_api_token: str
    linode_region: str
    linode_type: str
    linode_image: str
    linode_root_password: str
    linode_ssh_public_key: str

    # Optional Cloudflare Global API Key auth (alternative to API token)
    cloudflare_email: str = ""
    cloudflare_api_key: str = ""

    # Benchmark defaults
    linode_sender_type: str = "g6-dedicated-8"
    ssh_private_key_path: str = ""
    acme_email: str = ""
    vlan_label: str = "madbench-vlan"
    data_dir: str = str(DATA_DIR)
    bin_dir: str = str(BIN_DIR)
    logs_dir: str = str(LOGS_DIR)
    keys_dir: str = str(KEYS_DIR)
    state_file: str = str(DATA_DIR / "state.json")

    # Optional Sigma notifications & WebXDC report delivery (disabled by default)
    sigma_enabled: bool = False
    sigma_webxdc_enabled: bool = False
    sigma_bin: str = str(BIN_DIR / "sigma")
    sigma_data_path: str = str(DATA_DIR / "sigma")
    sigma_target: str = ""
    sigma_is_chat: bool = False

    def validate(self) -> None:
        required = {
            "CLOUDFLARE_ZONE_ID": self.cloudflare_zone_id,
            "CLOUDFLARE_DOMAIN": self.cloudflare_domain,
            "LINODE_API_TOKEN": self.linode_api_token,
        }
        missing = [name for name, val in required.items() if not val]
        if not self.cloudflare_api_token and not (self.cloudflare_email and self.cloudflare_api_key):
            missing.append("CLOUDFLARE_API_TOKEN (or CLOUDFLARE_EMAIL + CLOUDFLARE_API_KEY)")
        if missing:
            raise ValueError(f"Missing required environment variables: {', '.join(missing)}")


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def load_settings(env_path: Path = DEFAULT_ENV_PATH, override: bool = False) -> Settings:
    load_dotenv(env_path=env_path, override=override)
    return Settings(
        cloudflare_api_token=os.environ.get("CLOUDFLARE_API_TOKEN", ""),
        cloudflare_zone_id=os.environ.get("CLOUDFLARE_ZONE_ID", ""),
        cloudflare_domain=os.environ.get("CLOUDFLARE_DOMAIN", ""),
        cloudflare_email=os.environ.get("CLOUDFLARE_EMAIL", ""),
        cloudflare_api_key=os.environ.get("CLOUDFLARE_API_KEY", ""),
        linode_api_token=os.environ.get("LINODE_API_TOKEN", ""),
        linode_region=os.environ.get("LINODE_REGION", "eu-central"),
        linode_type=os.environ.get("LINODE_TYPE", "g6-dedicated-2"),
        linode_image=os.environ.get("LINODE_IMAGE", "linode/debian12"),
        linode_root_password=os.environ.get("LINODE_ROOT_PASSWORD", ""),
        linode_ssh_public_key=os.environ.get("LINODE_SSH_PUBLIC_KEY", ""),
        linode_sender_type=os.environ.get("LINODE_SENDER_TYPE", "g6-dedicated-8"),
        ssh_private_key_path=os.environ.get("MADBENCH_SSH_KEY_PATH", ""),
        acme_email=os.environ.get("MADBENCH_ACME_EMAIL", ""),
        vlan_label=os.environ.get("MADBENCH_VLAN_LABEL", "madbench-vlan"),
        data_dir=os.environ.get("MADBENCH_DATA_DIR", str(DATA_DIR)),
        bin_dir=os.environ.get("MADBENCH_BIN_DIR", str(BIN_DIR)),
        logs_dir=os.environ.get("MADBENCH_LOGS_DIR", str(LOGS_DIR)),
        keys_dir=os.environ.get("MADBENCH_KEYS_DIR", str(KEYS_DIR)),
        state_file=os.environ.get("MADBENCH_STATE_FILE", str(DATA_DIR / "state.json")),
        sigma_enabled=_env_bool("SIGMA_ENABLED", False),
        sigma_webxdc_enabled=_env_bool("SIGMA_WEBXDC_ENABLED", False),
        sigma_bin=os.environ.get("SIGMA_BIN", str(BIN_DIR / "sigma")),
        sigma_data_path=os.environ.get("SIGMA_DATA_PATH", str(DATA_DIR / "sigma")),
        sigma_target=os.environ.get("SIGMA_TARGET", ""),
        sigma_is_chat=_env_bool("SIGMA_IS_CHAT", False),
    )


settings = load_settings()
