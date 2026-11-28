# -*- coding: utf-8 -*-
"""失败测甲：无仓可平时平仓，成交表不得留下孤儿成交。

夹具键「半仓开平」造事故：旧写口先落成交、再查仓位、报错不回滚，
导致有成交无仓位的半态被提交。开平与仓位必须同事务同成同败。
"""
import pytest

pytestmark = pytest.mark.asyncio


async def _login(client):
    resp = await client.post("/api/login", json={"username": "admin", "password": "123456"})
    assert resp.status_code == 200


def _halfstate_fixture() -> dict:
    from services import 夹具 as fix_svc

    res = fix_svc.read_fixture("simtx_halfstate.json")
    assert res.get("ok"), res
    data = res["data"]
    assert data["key"] == "半仓开平"
    return data


async def _symbol_id(client, code: str) -> int:
    resp = await client.get("/api/symbols")
    items = (await resp.get_json()).get("items") or []
    for it in items:
        if it["代码"] == code:
            return it["id"]
    raise AssertionError(f"品种不存在: {code}")


async def _trades(client) -> list:
    resp = await client.get("/api/sim/trades")
    return (await resp.get_json()).get("items") or []


async def _positions(client) -> list:
    resp = await client.get("/api/sim/positions")
    return (await resp.get_json()).get("items") or []


async def test_close_without_position_leaves_no_orphan_trade(client):
    await _login(client)
    fix = _halfstate_fixture()
    accident = fix["事故单"]
    sid = await _symbol_id(client, accident["品种代码"])

    before_trades = await _trades(client)
    before_positions = await _positions(client)

    resp = await client.post(
        "/api/sim/order",
        json={
            "symbol_id": sid,
            "direction": accident["方向"],
            "offset": accident["开平"],
            "lots": accident["手数"],
        },
    )
    # 业务上必须拒单
    assert resp.status_code == 400
    body = await resp.get_json()
    assert body.get("ok") is False
    assert "无可平仓位" in (body.get("error") or "")

    # 同败：成交表不得新增孤儿成交（夹具断言 成交表新增 == 0）
    after_trades = await _trades(client)
    assert len(after_trades) - len(before_trades) == fix["断言"]["成交表新增"], (
        "拒单后成交表仍留下孤儿成交（有成交无仓位半态）: "
        f"{[t for t in after_trades if t not in before_trades]}"
    )

    # 仓位表同样不得多出半仓
    after_positions = await _positions(client)
    assert len(after_positions) - len(before_positions) == fix["断言"]["仓位表新增"]

    # 仿真簿详情联查必须账实相符
    cons = await client.get("/api/sim/consistency")
    assert cons.status_code == 200
    cj = await cons.get_json()
    assert cj.get("ok") is True and cj.get("items") == [], f"半态未清: {cj}"
