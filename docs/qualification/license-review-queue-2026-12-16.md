# License review queue — 2026-12-16

The current inventory is bound to `requirements-dev.lock` SHA256
`e5c0416cc88bfc6e295ae45c7e31be8fc68f9159e9c38f54b2dc205116a71d2b`.
The fail-closed license gate reports 22 exact locked distributions without a
review decision. This queue is an approval input, not an approval.

| Package | Version | Decision | Reviewer | Evidence checked | Rationale |
| --- | ---: | --- | --- | --- | --- |
| boolean-py | 5.0 | pending |  |  |  |
| cachecontrol | 0.14.4 | pending |  |  |  |
| certifi | 2026.10.23 | pending |  |  |  |
| charset-normalizer | 3.5.2 | pending |  |  |  |
| cyclonedx-python-lib | 11.12.0 | pending |  |  |  |
| defusedxml | 0.7.1 | pending |  |  |  |
| filelock | 4.3.0 | pending |  |  |  |
| idna | 3.20 | pending |  |  |  |
| license-expression | 30.4.4 | pending |  |  |  |
| msgpack | 1.2.4 | pending |  |  |  |
| packageurl-python | 0.17.6 | pending |  |  |  |
| pip-api | 0.0.35 | pending |  |  |  |
| pip-audit | 2.10.1 | pending |  |  |  |
| pip-requirements-parser | 32.0.1 | pending |  |  |  |
| pip | 26.2.2 | pending |  |  |  |
| py-serializable | 2.1.0 | pending |  |  |  |
| pyparsing | 3.3.3 | pending |  |  |  |
| pyyaml-ft | 8.0.0 | pending |  |  |  |
| requests | 2.34.2 | pending |  |  |  |
| tomli-w | 1.2.0 | pending |  |  |  |
| urllib3 | 2.8.0 | pending |  |  |  |

Required evidence for each decision is the exact distribution license material
recorded in `third_party/licenses-v1.json`. The gate must be rerun after the
policy file is reviewed. Until then, release remains `NO-GO`.
