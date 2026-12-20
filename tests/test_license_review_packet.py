import json
from pathlib import Path

from tools.license_review_packet import build


def test_packet_contains_only_unresolved_packages(tmp_path: Path):
    inventory = tmp_path / "inventory.json"
    policy = tmp_path / "policy.json"
    inventory.write_text(
        json.dumps(
            {
                "packages": [
                    {
                        "package": "approved",
                        "version": "1",
                        "declared_license_files": [],
                        "license_files": [],
                        "evidence_sha256": "a",
                    },
                    {
                        "package": "pending",
                        "version": "2",
                        "declared_license_files": ["LICENSE"],
                        "license_files": [{"path": "LICENSE"}],
                        "evidence_sha256": "b",
                    },
                ]
            }
        )
    )
    policy.write_text(json.dumps({"reviews": {"approved==1": {"allow": True}}}))
    packet = build(inventory, policy)
    assert packet["count"] == 1
    assert packet["packages"][0]["package"] == "pending"
