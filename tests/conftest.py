import json
from pathlib import Path
import pytest
from app.config import Settings
from app.schemas.models import StyleProfile

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def settings(tmp_path):
    s = Settings(data_dir=str(tmp_path))
    s.ensure_dirs()
    return s


@pytest.fixture
def style():
    return StyleProfile.model_validate(json.loads((ROOT / "styles/reference-style.json").read_text()))
