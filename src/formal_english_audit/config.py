from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlparse

import httpx
import yaml
from platformdirs import user_config_path, user_data_path
from pydantic import BaseModel, ConfigDict, Field, model_validator

ASSETS = Path(__file__).parent / "assets"


def data_root() -> Path:
    return Path(os.environ.get("FORMAL_ENGLISH_AUDIT_DATA", user_data_path("formal-english-audit")))


def config_path() -> Path:
    return Path(
        os.environ.get(
            "FORMAL_ENGLISH_AUDIT_CONFIG", user_config_path("formal-english-audit") / "config.yaml"
        )
    )


def local_url(url: str, allow_remote: bool = False) -> str:
    parsed = urlparse(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Expected an HTTP(S) endpoint without embedded credentials")
    if not allow_remote and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError(
            "Remote endpoints require allow_remote=true; use a loopback SSH tunnel for local-only operation"
        )
    return url.rstrip("/")


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    endpoint: str = "http://127.0.0.1:8000/v1"
    model: str = "qwen3.8-27b-frozenlock"
    api_key_env: str | None = None
    allow_remote: bool = False
    mode: str = "exhaustive"
    batch_size: int = Field(default=2, ge=1, le=128)
    concurrency: int = Field(default=1, ge=1, le=8)
    model_message_limit: int = Field(default=3000, ge=0, le=1000000)
    model_time_budget: float = Field(default=10800, ge=0.05, le=604800)
    retries: int = Field(default=2, ge=0, le=8)
    timeout: float = Field(default=300, ge=1, le=3600)
    max_input_chars: int = Field(default=24000, ge=256)
    max_tokens: int = Field(default=8192, ge=512)
    temperature: float = Field(default=0.1, ge=0, le=2)
    response_format: str = "json_object"
    extra_body: dict = Field(default_factory=dict)
    languagetool_url: str | None = "http://127.0.0.1:18081"
    errant: bool = True
    policy: str = "en-GB-formal"

    @model_validator(mode="after")
    def validate_settings(self):
        self.endpoint = local_url(self.endpoint, self.allow_remote)
        if self.languagetool_url:
            self.languagetool_url = local_url(self.languagetool_url, self.allow_remote)
        if self.mode not in {"standard", "exhaustive", "targeted", "screened"}:
            raise ValueError("mode must be standard, exhaustive, targeted or screened")
        if self.mode == "screened" and not self.languagetool_url:
            raise ValueError("screened mode requires a local LanguageTool service")
        if self.response_format not in {"json_object", "json_schema", "none"}:
            raise ValueError("response_format must be json_object, json_schema or none")
        reserved = {"model", "messages", "max_tokens", "temperature", "response_format", "stream"}
        if reserved & self.extra_body.keys():
            raise ValueError("extra_body cannot override core request fields")
        return self


def load_settings(overrides: dict | None = None) -> Settings:
    values = yaml.safe_load(config_path().read_text()) if config_path().exists() else {}
    values = values or {}
    for env, key in [
        ("FORMAL_ENGLISH_AUDIT_ENDPOINT", "endpoint"),
        ("FORMAL_ENGLISH_AUDIT_MODEL", "model"),
    ]:
        if env in os.environ:
            values[key] = os.environ[env]
    values.update({k: v for k, v in (overrides or {}).items() if v is not None})
    return Settings(**values)


def load_assets(settings: Settings) -> dict:
    policy_path = Path(settings.policy)
    if not policy_path.is_file():
        policy_path = ASSETS / "policies" / f"{settings.policy}.yaml"
    policy = yaml.safe_load(policy_path.read_text())
    taxonomy = yaml.safe_load((ASSETS / "rules.yaml").read_text())
    references = yaml.safe_load((ASSETS / "references.yaml").read_text())
    prompt = (ASSETS / "audit-prompt.txt").read_text()
    if settings.mode in {"targeted", "screened"}:
        prompt = prompt.replace("prompt version 2.1.0", "prompt version 2.2.0")
        prompt += (ASSETS / "compact-protocol.txt").read_text()
    if not isinstance(policy.get("settings"), dict) or not taxonomy.get("rules"):
        raise ValueError("Invalid policy or taxonomy")
    for name in ["contractions", "fragments", "terminal_punctuation"]:
        if policy["settings"].get(name) not in {"allow", "flag"}:
            raise ValueError(f"Policy setting {name} must be allow or flag")
    if policy["settings"].get("spelling") not in {"ise", "ize", "either"}:
        raise ValueError("Policy spelling must be ise, ize or either")
    if policy["settings"].get("serial_comma") not in {"required", "avoid_unnecessary", "either"}:
        raise ValueError("Invalid serial_comma policy")
    override = policy.get("overrides", {}).get("serial_comma")
    if override and policy["settings"]["serial_comma"] != override["setting"]:
        raise ValueError("serial_comma setting conflicts with the explicit user override")
    from .references import attach_references
    from .source_library import list_documents

    library = list_documents()
    for source_id, source in references["sources"].items():
        source["local_extents"] = sorted(
            {d["extent"] for d in library if d["source_id"] == source_id}
        )
        source["full_text_available"] = (
            source.get("full_text_available", False) or "full" in source["local_extents"]
        )
    taxonomy = attach_references(taxonomy, policy, references)
    bundle = {
        "policy": policy,
        "taxonomy": taxonomy,
        "prompt": prompt,
        "prompt_version": "2.2.0" if settings.mode in {"targeted", "screened"} else "2.1.0",
        "references": references,
        "library_snapshot": library,
    }
    bundle["sha256"] = hashlib.sha256(json.dumps(bundle, sort_keys=True).encode()).hexdigest()
    return bundle


async def discover_endpoints() -> list[dict]:
    import asyncio

    candidates = {"http://127.0.0.1:8000/v1"}
    models = Path.home() / ".pi/agent/models.json"
    if models.exists():
        for provider in json.loads(models.read_text()).get("providers", {}).values():
            url = provider.get("baseUrl", "")
            try:
                candidates.add(local_url(url))
            except ValueError:
                pass
    # Pi's installed Qwen launcher allocates loopback forwards in this range.
    candidates.update(f"http://127.0.0.1:{p}/v1" for p in range(8012, 8100))
    async with httpx.AsyncClient(timeout=1, trust_env=False) as client:

        async def inspect(url):
            try:
                response = await client.get(url + "/models")
                response.raise_for_status()
                return {"endpoint": url, "models": [m["id"] for m in response.json()["data"]]}
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                return None

        return [v for v in await asyncio.gather(*(inspect(url) for url in sorted(candidates))) if v]
