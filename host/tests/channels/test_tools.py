"""Channel work tools are scoped to a channel lane and enforce assignment budgets."""

from pathlib import Path

import pytest
from support.chat import connected, error_body, load_modules, mint_id, ok, request

pytestmark = pytest.mark.xfail(strict=False, reason="green after W5")


async def test_channel_membership_lead_and_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")

    async with connected(tmp_path, monkeypatch) as (_, client):
        lead, _ = await request(client, "bots.create", {"name": "Lead", "op_id": mint_id("op_")})
        member = ok(lead)["id"]
        channel, _ = await request(
            client,
            "channels.create",
            {
                "name": "Team",
                "purpose": "Triage",
                "lead_bot_id": member,
                "member_bot_ids": [member],
                "op_id": mint_id("op_"),
            },
        )
        cid = ok(channel)["id"]
        fetched, _ = await request(client, "channels.get", {"channel_id": cid})
        assert ok(fetched)["lead_bot_id"] == member
        archived, _ = await request(
            client, "channels.archive", {"channel_id": cid, "op_id": mint_id("op_")}
        )
        ok(archived)
        stopped, _ = await request(
            client, "channels.post", {"channel_id": cid, "text": "late", "op_id": mint_id("op_")}
        )
        assert error_body(stopped)["code"] != "method_not_found"


@pytest.mark.parametrize(("assigned", "active"), [(8, 0), (2, 2)])
def test_channel_assignment_budget(assigned: int, active: int) -> None:
    from sevn.channels.tools import check_assignment_limit
    from sevn.domain.errors import DomainError

    with pytest.raises(DomainError, match="assignment") as error:
        check_assignment_limit(assigned=assigned, active=active, max_assignments=8, max_active=2)
    assert error.value.code == "channel_limit"
