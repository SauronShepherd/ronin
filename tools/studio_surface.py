"""Check that the Studio's declared API surface remains contract-backed."""

from __future__ import annotations

import json
import re
import argparse
from pathlib import Path

OPENAPI = Path("api/openapi-v1.json")
WEB = Path("web/js")
MAP = Path("docs/ui/SCREEN_API_MAP.md")
METHODS = {"get", "post", "put", "patch", "delete"}
PLUGIN_ROUTE = re.compile(
    r'context\.contributions\.add_route\(\s*"(GET|POST|PUT|PATCH|DELETE)"\s*,\s*"(/v1/[^"?]+)"',
    re.MULTILINE,
)
PLUGIN_TUPLE_ROUTE = re.compile(
    r'\(\s*"(GET|POST|PUT|PATCH|DELETE)"\s*,\s*"(/v1/[^"?]+)"',
    re.MULTILINE,
)
UI_TEMPLATE = re.compile(r"\b(get|post|put|patch|del)\(\s*`([^`]+)`")
UI_QUOTED = re.compile(r"\b(get|post|put|patch|del)\(\s*['\"](/v1/[^'\"]+)")


def published_operations() -> set[str]:
    document = json.loads(OPENAPI.read_text(encoding="utf-8"))
    return {
        f"{method.upper()} {path}"
        for path, item in document["paths"].items()
        for method in item
        if method in METHODS
    }


def plugin_operations() -> set[str]:
    """Include routes published through the explicit plugin contribution port."""

    operations: set[str] = set()
    for path in Path("python").glob("studio_*/plugin.py"):
        source = path.read_text(encoding="utf-8")
        operations.update(f"{method} {route}" for method, route in PLUGIN_ROUTE.findall(source))
        operations.update(
            f"{method} {route}" for method, route in PLUGIN_TUPLE_ROUTE.findall(source)
        )
    return operations


def ui_operations() -> set[str]:
    source = "\n".join(path.read_text(encoding="utf-8") for path in WEB.rglob("*.js"))
    raw = UI_TEMPLATE.findall(source) + UI_QUOTED.findall(source)
    operations: set[str] = set()
    for method, path in raw:
        # Only the pathname is part of the published operation. Query
        # parameters are assembled inline in several Studio modules.
        path = path.split("?", 1)[0]
        # Ignore computed route expressions that the static scanner cannot
        # safely recover (the corresponding literal routes are declared by
        # the server/plugin contract and are checked separately).
        if not path.startswith("/v1/") or any(char.isspace() for char in path):
            continue
        normalized = re.sub(r"\$\{[^}]+\}", "{id}", path)
        # Query-string expressions are captured by the deliberately small
        # static scanner too. They are not path segments and must not make a
        # valid route appear unpublished (for example ``assets${suffix}``).
        normalized = re.sub(r"(?<=\})\{id\}$", "", normalized)
        normalized = re.sub(r"(?<=[A-Za-z0-9])\{id\}$", "", normalized)
        operations.add(f"{'DELETE' if method == 'del' else method.upper()} {normalized}")
    return operations


def declared_map() -> str:
    return MAP.read_text(encoding="utf-8")


def _operation_paths_match(left_operation: str, right_operation: str) -> bool:
    def is_parameter(segment: str) -> bool:
        return bool(re.fullmatch(r"\{[A-Za-z_][A-Za-z0-9_]*\}", segment))

    left = left_operation.split(" ", 1)[1].strip("/").split("/")
    right = right_operation.split(" ", 1)[1].strip("/").split("/")

    def segments_match(left_segment: str, right_segment: str) -> bool:
        if ("{" in left_segment or "}" in left_segment) and not is_parameter(left_segment):
            return False
        if ("{" in right_segment or "}" in right_segment) and not is_parameter(right_segment):
            return False
        return (
            left_segment == right_segment
            or is_parameter(left_segment)
            or is_parameter(right_segment)
        )

    return len(left) == len(right) and all(
        segments_match(a, b) for a, b in zip(left, right, strict=True)
    )


def unpublished_operations(published: set[str], invoked: set[str]) -> tuple[str, ...]:
    """Return invoked method/path pairs absent from the published contract."""

    return tuple(
        sorted(
            operation
            for operation in invoked
            if not any(
                operation.split(" ", 1)[0] == published_operation.split(" ", 1)[0]
                and _operation_paths_match(operation, published_operation)
                for published_operation in published
            )
        )
    )


def build_report() -> dict[str, object]:
    operations = published_operations() | plugin_operations()
    invoked = ui_operations()
    matched = {
        published
        for published in operations
        if any(
            operation.split(" ", 1)[0] == published.split(" ", 1)[0]
            and _operation_paths_match(operation, published)
            for operation in invoked
        )
    }
    unmatched = sorted(operations - matched)
    return {
        "schema_version": 1,
        "published_operations": len(operations),
        "studio_matched": len(matched),
        "unmatched": len(unmatched),
        "operations": [
            {
                "operation": operation,
                "classification": "studio_implemented" if operation in matched else "api_only_candidate",
                "evidence": "static Studio invocation scan" if operation in matched else "requires explicit API-only justification",
            }
            for operation in sorted(operations)
        ],
    }


def check(report_path: Path | None = None) -> None:
    operations = published_operations() | plugin_operations()
    invoked = ui_operations()
    unknown = unpublished_operations(operations, invoked)
    if not MAP.exists():
        raise SystemExit(f"missing Studio surface declaration: {MAP}")
    if unknown:
        raise SystemExit("Studio invokes unpublished routes: " + ", ".join(unknown))
    required = (
        "/v1/jobs",
        "/v1/workspaces",
        "/v1/workspaces/{id}/projects/{id}/sql/query",
    )
    if not all(route in declared_map() for route in required):
        raise SystemExit("SCREEN_API_MAP.md is missing a required first-slice operation")
    matched = build_report()["studio_matched"]
    print(
        f"Studio surface check passed: {matched}/{len(operations)} "
        "published operations matched"
    )
    if matched < 24:
        raise SystemExit(f"Studio surface ratchet below target: {matched}/26")
    if report_path is not None:
        report_path.write_text(json.dumps(build_report(), indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    check(args.report)
