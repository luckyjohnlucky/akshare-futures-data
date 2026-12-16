#!/usr/bin/env bash
set -euo pipefail

workflow=".github/workflows/collect.yml"
[[ -f "$workflow" ]]

grep -Eq '^  workflow_dispatch:[[:space:]]*$' "$workflow"
! grep -Eq '^  schedule:' "$workflow"
grep -A2 -F 'name: Fetch current main-contract mapping (independent)' "$workflow" | grep -q 'run: python fetch_main_contracts.py'
grep -A3 -F 'name: Fetch current main-contract mapping (independent)' "$workflow" | grep -q 'continue-on-error: true'
grep -Fq 'if [ -f "output/main_contract_snapshot_observations.csv" ]; then' "$workflow"
grep -Fq 'FILES+=" output/main_contract_snapshot_observations.csv"' "$workflow"

echo "Workflow static checks: PASS"
