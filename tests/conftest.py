import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def raw_lead() -> dict:
    return json.loads((FIXTURES / "validate_lead_synthetic.json").read_text())
