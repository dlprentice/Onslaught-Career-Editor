# SPDX-License-Identifier: GPL-3.0-only
# Thin inner-loop entrypoints for onslaught-toolkit (wraps canonical Python scripts).

set shell := ["bash", "-euo", "pipefail", "-c"]

default:
    @just --list

# Run all repository verification gates (safety, docs, tool tests)
check *args:
    python3 -B tools/check.py {{args}}

# Run documentation link and header checks
docs:
    python3 -B tools/check.py docs

# Run public payload and secret safety checks
safety:
    python3 -B tools/check.py safety

# Run all registered tool unit test suites
tools:
    python3 -B tools/check.py tools

# Run content catalogue test suite
catalog:
    python3 -B tools/check.py catalog

# Run content inventory test suite
inventory:
    python3 -B tools/check.py inventory

# Verify REUSE 3.3 licence compliance
reuse:
    reuse lint
