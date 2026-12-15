# Ronin version matrix

This checkout is an engineering alpha, not a Public v1 release candidate.

| Surface | Current alpha | Public v1 release line | Rule |
|---|---|---|---|
| Root `ronin-studio` package | `0.1.0a0` | `0.1.0` | Release line requires a new approved candidate |
| `pyronin` SDK | `0.1.0a0` | `0.1.0` | Must match the root alpha line before packaging |
| Performance plugin | `0.1.0a0` | `0.1.0` | Plugin metadata is candidate-bound |
| Testkit plugin | `0.1.0a0` | `0.1.0` | Testkit dependency lower bound follows the alpha line |
| Helm chart | `0.1.0-alpha.0` / appVersion `0.1.0a0` | `0.1.0` | Helm uses SemVer spelling while `appVersion` identifies the same canonical alpha candidate |
| Canonical source | `VERSION` | maintainer-approved tag | All surfaces must be checked against `VERSION` |

The alpha version is intentionally not a release approval. A release must
select and approve the `0.1.0` line separately and qualify a new exact SHA.
Historical documents may mention older versions; they are not current metadata
and must not be used to establish a release claim.
