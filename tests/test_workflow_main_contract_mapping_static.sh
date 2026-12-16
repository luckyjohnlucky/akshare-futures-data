#!/usr/bin/env bash
set -euo pipefail

workflow=".github/workflows/build-main-contract-rollovers.yml"
[[ -f "$workflow" ]]

grep -Eq '^  workflow_dispatch:[[:space:]]*$' "$workflow"
! grep -Eq '^  (push|pull_request|schedule):' "$workflow"
grep -Fq 'python build_main_contract_rollovers.py --workers 4 --retries 3' "$workflow"
grep -Fq 'GITHUB_REF_NAME' "$workflow"
grep -Fq '"main"' "$workflow"
grep -Fq 'output/main_contract_observations.csv' "$workflow"
grep -Fq 'output/main_contract_rollovers.csv' "$workflow"
grep -Fq 'output/main_contract_mapping_manifest.json' "$workflow"
grep -A2 -F 'name: Commit mapping outputs and diagnostics' "$workflow" | grep -q 'if: always()'

# Historical backfill must remain separate from the routine collection workflow.
! grep -Fq 'build_main_contract_rollovers.py' .github/workflows/collect.yml

echo "Historical mapping workflow static checks: PASS"
