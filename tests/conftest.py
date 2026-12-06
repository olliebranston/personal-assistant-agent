"""Shared test setup.

CLAUDE.md: the suite runs fully offline. Most FPL tests stub fpl_client
calls one by one; this guard covers the two network paths added in the Dec
2026 rebuild (Solio's feed, the Overall-league standings used to sample
elite managers) so an older test that doesn't know about them can't reach
the internet. Tests that exercise those paths monkeypatch over this.
"""

import pytest

from services import fpl_client, fpl_external


@pytest.fixture(autouse=True)
def _no_external_fpl_network(monkeypatch):
    async def _no_feed():
        return None

    async def _no_league_page(league_id, page):
        raise fpl_client.FPLError("network disabled in tests")

    monkeypatch.setattr(fpl_external, "fetch_feed", _no_feed)
    monkeypatch.setattr(fpl_client, "league_page", _no_league_page)
