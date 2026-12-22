import json
from pathlib import Path

from tools.studio_surface import build_report


def test_studio_surface_report_reconciles_all_published_operations() -> None:
    report = build_report()
    assert report["published_operations"] == 242
    assert report["studio_matched"] == 133
    assert report["unmatched"] == 109
    operations = report["operations"]
    assert len(operations) == 242
    assert len({item["operation"] for item in operations}) == 242
    assert all(item["classification"] in {"studio_implemented", "api_only_candidate"} for item in operations)
