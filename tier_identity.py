"""Tier identity for the sensor ingestors.

Every record the sidecar publishes names the tier that produced it
(`origin_node` / `provenance`), so the tier must be declared by the
deployer. There is no default: an unset or blank value refuses to start.
"""
from __future__ import annotations

import logging
import os
import sys
from collections.abc import Mapping

EDGE_VAR = "OPENDDIL_EDGE_ID"
REGION_VAR = "OPENDDIL_REGION_ID"


class TierIdentityMissing(ValueError):
    """A required tier identity variable is unset or blank."""


def read_tier_identity(environ: Mapping[str, str] | None = None) -> tuple[str, str]:
    env = os.environ if environ is None else environ
    edge = (env.get(EDGE_VAR) or "").strip()
    region = (env.get(REGION_VAR) or "").strip()
    missing = [name for name, val in ((EDGE_VAR, edge), (REGION_VAR, region)) if not val]
    if missing:
        raise TierIdentityMissing(
            f"{', '.join(missing)} not set: the tier identity must be declared"
        )
    return edge, region


def require_tier_identity(
    component: str,
    log: logging.Logger,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    try:
        return read_tier_identity(environ)
    except TierIdentityMissing as exc:
        log.critical("%s: %s. Refusing to start.", component, exc)
        sys.exit(1)
