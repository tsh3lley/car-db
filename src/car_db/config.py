from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class SourceConfig:
    source: str
    archive_url: str | None = None
    search_url: str | None = None


@dataclass
class ModelConfig:
    id: str
    name: str
    year_min: int | None
    year_max: int | None
    sources: list[SourceConfig] = field(default_factory=list)
    exclude_title_patterns: list[str] = field(default_factory=list)
    path: Path | None = None


def load_model(model_dir: Path) -> ModelConfig:
    yaml_path = model_dir / "model.yaml"
    data = yaml.safe_load(yaml_path.read_text())
    sources = [SourceConfig(**s) for s in data.get("sources", [])]
    filters = data.get("filters") or {}
    return ModelConfig(
        id=data["id"],
        name=data["name"],
        year_min=data.get("year_min"),
        year_max=data.get("year_max"),
        sources=sources,
        exclude_title_patterns=filters.get("exclude_title_patterns", []) or [],
        path=model_dir,
    )


def find_model(repo_root: Path, model_id: str) -> ModelConfig:
    model_dir = repo_root / "models" / model_id
    if not (model_dir / "model.yaml").exists():
        raise FileNotFoundError(f"No model.yaml found at {model_dir}")
    return load_model(model_dir)
