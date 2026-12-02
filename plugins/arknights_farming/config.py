from pydantic import BaseModel, Field, ValidationInfo, field_validator

from .matching import DEFAULT_MATERIAL_PATTERNS, DEFAULT_OVERVIEW_PATTERNS, validate_patterns


class Config(BaseModel):
    arknights_farming_regex_enabled: bool = False
    arknights_farming_overview_patterns: list[str] = Field(default_factory=lambda: list(DEFAULT_OVERVIEW_PATTERNS))
    arknights_farming_material_patterns: list[str] = Field(default_factory=lambda: list(DEFAULT_MATERIAL_PATTERNS))

    @field_validator("arknights_farming_overview_patterns", "arknights_farming_material_patterns")
    @classmethod
    def valid_patterns(cls, patterns: list[str], info: ValidationInfo) -> list[str]:
        return validate_patterns(patterns, material=info.field_name == "arknights_farming_material_patterns")
