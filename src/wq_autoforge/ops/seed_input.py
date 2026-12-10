"""Shared seed intake contract for manual and automatic scouting."""

from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, StringConstraints, model_validator

from ..config import Config, Track

Identifier = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9_.:-]{1,100}$")]
Expression = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class SeedInput(Config):
    track: Track = "theme"
    region: Identifier
    universe: Identifier
    delay: Annotated[int, Field(ge=0, le=1)] = 1
    dataset_id: Identifier | Literal[""] = ""
    hypothesis: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    prototype_expressions: Annotated[list[Expression], Field(max_length=24)]
    priority: Annotated[int, Field(ge=0, le=100)] = 80
    theme_id: Identifier | Literal[""] = ""
    pyramid_key: Identifier | Literal[""] = ""
    stop_criteria: dict = Field(default_factory=dict)
    notes: Annotated[str, Field(max_length=4000)] = ""

    @model_validator(mode="after")
    def validate_scope(self):
        if self.track != "super_alpha" and not self.dataset_id:
            raise ValueError("dataset_id is required for Theme and Pyramid")
        if self.track == "super_alpha" and self.region.upper() == "ALL":
            raise ValueError("SUPER does not support region=ALL")
        return self

    def enqueue(self, store, *, source: str) -> str:
        fields = self.model_dump(exclude={"prototype_expressions", "stop_criteria"})
        seed_id = uuid4().hex
        store.upsert_idea_seed(seed_id=seed_id, **fields, prototype_expressions_json=self.prototype_expressions,
                              stop_criteria_json=self.stop_criteria, created_by=source)
        return seed_id
