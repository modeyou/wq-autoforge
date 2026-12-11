"""Typed configuration read afresh at each decision boundary."""

import os
from datetime import datetime
from math import isclose
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretStr, model_validator

Track = Literal["theme", "pyramid", "super_alpha"]
RefillBackend = Literal["antigravity_gemini", "llm_router_gpt"]
REFILL_BACKENDS = ("antigravity_gemini", "llm_router_gpt")
PositiveCount = Annotated[int, Field(gt=0)]
Fraction = Annotated[float, Field(ge=0, le=1)]


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ThemeConfig(Config):
    prefer_3x: bool
    ppa_theme_weight: Fraction
    require_matches_themes: bool
    require_failed_ra_zero: bool
    require_single_dataset_for_3x: bool
    require_risk_neutralized: bool
    star_s_fitness: float
    star_a_fitness: float
    star_s_prod_corr: Fraction
    max_prod_corr: Fraction
    max_self_corr: Fraction
    recent_3y_cv_max: Fraction
    decay_ratio_min: Fraction
    turnover_sweet_spot: tuple[Fraction, Fraction]
    auto_set_properties: bool


class PyramidConfig(Config):
    min_sharpe: float
    chn_min_sharpe: float
    chn_min_returns: float
    min_fitness: float
    min_2y_sharpe: float
    min_margin_bp: float
    turnover_range: tuple[Fraction, Fraction]
    require_risk_neutralized: bool
    risk_neut_min_sharpe: float
    risk_neut_min_fitness: float
    risk_neut_min_margin_bp: float
    max_operators: PositiveCount
    ppa_403_fallback_max_operators: PositiveCount
    field_count_range: tuple[PositiveCount, PositiveCount]
    require_single_dataset: bool
    max_pyramids_per_alpha: PositiveCount
    pyramid_complete_count: PositiveCount
    require_failed_ra_zero: bool
    max_prod_corr: Fraction
    max_self_corr: Fraction
    max_mutual_corr: Fraction
    max_trade: Literal["ON", "OFF"]
    banned_operators: list[str]
    diversity_review_every_n_batches: PositiveCount
    auto_set_properties: bool


class SuperMetricTier(Config):
    min_sharpe: float
    min_fitness: float
    max_prod_corr: Fraction


class SuperPoolTier(Config):
    max_prod_corr: Fraction
    max_mutual_corr: Fraction


class SuperAlphaConfig(Config):
    tier_36: SuperMetricTier
    tier_35: SuperMetricTier
    tier_a: SuperPoolTier
    min_pool_size: PositiveCount
    preferred_pool_size: PositiveCount
    default_neutralizations: list[str]
    decay: Annotated[int, Field(ge=0)]
    auto_set_properties: bool


class WeightedConfig(Config):
    daily_sim_limit: PositiveCount
    track_weights: dict[Track, Fraction]

    @model_validator(mode="after")
    def validate_weights(self):
        if set(self.track_weights) != {"theme", "pyramid", "super_alpha"} or not isclose(
            sum(self.track_weights.values()), 1
        ):
            raise ValueError("track_weights must cover all three tracks and sum to 1")
        return self


class TracksConfig(WeightedConfig):
    reserve_sim_buffer: Annotated[int, Field(ge=0)]
    max_concurrent_multisim: PositiveCount
    webdata_zip_path: Path
    never_auto_submit: Literal[True]
    theme: ThemeConfig
    pyramid: PyramidConfig
    super_alpha: SuperAlphaConfig

    @model_validator(mode="after")
    def validate_limits(self):
        for name, (lower, upper) in (
            ("turnover_sweet_spot", self.theme.turnover_sweet_spot),
            ("turnover_range", self.pyramid.turnover_range),
            ("field_count_range", self.pyramid.field_count_range),
            ("pool size", (self.super_alpha.min_pool_size, self.super_alpha.preferred_pool_size)),
        ):
            if lower > upper:
                raise ValueError(f"{name}: lower limit exceeds upper limit")
        if self.reserve_sim_buffer >= self.daily_sim_limit:
            raise ValueError("reserve_sim_buffer must be below daily_sim_limit")
        return self


class ProviderConfig(Config):
    base_url: HttpUrl
    wire_api: Literal["responses", "chat_completions"]
    api_key_env: str
    default_api_key: Literal["local"] | None = None
    timeout_seconds: Annotated[float, Field(gt=0)]

    @model_validator(mode="after")
    def validate_endpoint(self):
        url = self.base_url
        loopback = url.host in {"127.0.0.1", "localhost", "[::1]"}
        if url.username or url.password or url.query or url.fragment:
            raise ValueError("provider base_url cannot contain credentials, a query or a fragment")
        if not loopback and (url.scheme != "https" or self.default_api_key is not None):
            raise ValueError("remote providers require HTTPS and an environment credential")
        return self


class ModelCandidate(Config):
    provider: str
    model: str
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high", "xhigh"] | None = None


class RoleConfig(Config):
    candidates: Annotated[list[ModelCandidate], Field(min_length=1)]
    max_retries_per_model: Annotated[int, Field(ge=1, le=5)] = 3
    retry_backoff_seconds: Annotated[float, Field(ge=0, le=30)] = 1.0


class ModelsConfig(Config):
    providers: dict[str, ProviderConfig]
    roles: dict[str, RoleConfig]

    @model_validator(mode="after")
    def validate_providers(self):
        for name, role in self.roles.items():
            refs = [(candidate.provider, candidate.model) for candidate in role.candidates]
            if any(provider not in self.providers for provider, _ in refs):
                raise ValueError(f"role {name!r} references an unknown provider")
            if len(refs) != len(set(refs)):
                raise ValueError(f"role {name!r} repeats a candidate")
        return self


class CommanderRefillConfig(Config):
    enabled: bool = True
    min_pending_total: Annotated[int, Field(ge=0, le=50)] = 3
    cooldown_minutes: Annotated[int, Field(ge=5, le=1440)] = 60
    max_daily_refills: Annotated[int, Field(ge=1, le=24)] = 8
    target_seeds_per_refill: Annotated[int, Field(ge=2, le=30)] = 12
    backends: Annotated[list[RefillBackend], Field(min_length=1)] = Field(
        default_factory=lambda: list(REFILL_BACKENDS)
    )
    antigravity_model: Annotated[str, Field(min_length=1, max_length=80)] = "pro"
    scout_model: Annotated[str, Field(min_length=1, max_length=80)] = "auto"
    reuse_conversation: bool = True
    conversation_rotate_days: Annotated[int, Field(ge=1, le=30)] = 2

    @model_validator(mode="after")
    def validate_backends(self):
        if len(self.backends) != len(set(self.backends)):
            raise ValueError("commander_refill.backends must not repeat entries")
        return self


class PlanConfig(WeightedConfig):
    version: str
    updated_at: datetime
    daily_report_time_cst: Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")]
    active_focus: list[Track]
    notes: str
    commander_refill: CommanderRefillConfig = Field(default_factory=CommanderRefillConfig)


class NotifyConfig(Config):
    enabled: bool = False
    feishu_webhook_url: SecretStr = SecretStr("")
    feishu_secret: SecretStr = SecretStr("")


def load_tracks_config(path: Path = Path("config/tracks.json")) -> TracksConfig:
    return TracksConfig.model_validate_json(Path(path).read_text(encoding="utf-8-sig"))


def load_models_config(path: Path = Path("config/models.json")) -> ModelsConfig:
    return ModelsConfig.model_validate_json(Path(path).read_text(encoding="utf-8-sig"))


def load_plan(path: Path = Path("config/plan.json")) -> PlanConfig:
    return PlanConfig.model_validate_json(Path(path).read_text(encoding="utf-8-sig"))


def load_notify_config(path: Path = Path("config/notify.json")) -> NotifyConfig:
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return NotifyConfig()
    config = NotifyConfig.model_validate_json(raw)
    return config.model_copy(update={
        name: SecretStr(os.environ[variable])
        for name, variable in (
            ("feishu_webhook_url", "FEISHU_WEBHOOK_URL"), ("feishu_secret", "FEISHU_SECRET")
        )
        if variable in os.environ
    })
