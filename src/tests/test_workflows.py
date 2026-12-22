import re
from pathlib import Path


def test_codeql_init_and_analyze_share_one_commit():
    text = (Path(__file__).parents[2] / ".github/workflows/codeql.yml").read_text(encoding="utf-8")
    pins = re.findall(r"github/codeql-action/(?:init|analyze)@([0-9a-f]{40})", text)
    assert len(pins) == 2
    assert len(set(pins)) == 1
