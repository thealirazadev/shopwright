"""The dashboard lists a store's latest conversations; it must not scan every store's."""

import json
import uuid

import pytest
from sqlalchemy import Engine, text

from app.dashboard.router import CONVERSATIONS_SQL
from app.db import tenant_connection


@pytest.mark.parametrize("status", ["NULL", "'handoff'"], ids=["all", "handoff-queue"])
def test_the_conversation_list_uses_the_tenant_activity_index_under_rls(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID], status: str
) -> None:
    query = (
        CONVERSATIONS_SQL.text.replace(":t", f"'{tenants[0]}'::uuid")
        .replace(":status", status)
        .replace(":limit", "50")
    )
    with tenant_connection(app_engine, tenants[0]) as conn:
        # Rule the table scan out, so the plan shows whether the index can serve this query
        # at all with the RLS policy applied, whatever the size of the test table.
        conn.execute(text("SET LOCAL enable_seqscan = off"))
        plan = conn.execute(text(f"EXPLAIN (FORMAT JSON) {query}")).scalar_one()

    assert '"Index Name": "conversations_tenant_updated"' in json.dumps(plan)
