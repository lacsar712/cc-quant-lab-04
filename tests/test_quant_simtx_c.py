# -*- coding: utf-8 -*-
"""争用失败测：双开平并发顶锁，各留半态行。

夹具键「半仓开平」并发面：只有一手可平时发两笔平仓请求，
必须一笔成一笔败，且败者不得留下孤儿成交——开平与仓位同事务一把锁。
"""
import asyncio
import threading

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
    for it in (await resp.get_json()).get("items") or []:
        if it["代码"] == code:
            return it["id"]
    raise AssertionError(f"品种不存在: {code}")


async def _trades(client) -> list:
    resp = await client.get("/api/sim/trades")
    return (await resp.get_json()).get("items") or []


async def _open(client, sid: int, direction: str, lots: int):
    resp = await client.post(
        "/api/sim/order",
        json={"symbol_id": sid, "direction": direction, "offset": "开", "lots": lots},
    )
    assert (await resp.get_json()).get("ok") is True


async def _assert_books_clean(client, expect_close_trades: int):
    trades = await _trades(client)
    closes = [t for t in trades if t["开平"] == "平"]
    assert len(closes) == expect_close_trades, (
        f"平仓成交应为 {expect_close_trades} 笔，实际 {len(closes)} 笔——"
        f"败者留下孤儿成交半态行: {closes}"
    )
    pos = await client.get("/api/sim/positions")
    assert (await pos.get_json()).get("items") == [], "仓位应已全部平掉"
    cons = await client.get("/api/sim/consistency")
    cj = await cons.get_json()
    assert cj.get("ok") is True and cj.get("items") == [], f"半态未清: {cj}"


async def test_concurrent_double_close_leaves_no_halfstate(client):
    await _login(client)
    conc = _halfstate_fixture()["并发"]
    sid = await _symbol_id(client, conc["品种代码"])
    await _open(client, sid, conc["方向"], conc["开手数"])

    # 并发双平仓顶锁：只有 1 手可平，发 N 笔平仓请求
    n = conc["并发平仓请求"]
    resps = await asyncio.gather(
        *[
            client.post(
                "/api/sim/order",
                json={
                    "symbol_id": sid,
                    "direction": conc["方向"],
                    "offset": "平",
                    "lots": conc["平手数"],
                },
            )
            for _ in range(n)
        ]
    )
    bodies = [await r.get_json() for r in resps]
    oks = [b for b in bodies if b.get("ok")]
    assert len(oks) == 1, f"只应成交一笔平仓，实际: {bodies}"
    await _assert_books_clean(client, expect_close_trades=1)


async def test_service_level_lock_press_leaves_no_halfstate(client):
    """绕过 HTTP，两线程直顶写口：同事务一把锁必须挡住第二笔平仓。"""
    await _login(client)
    conc = _halfstate_fixture()["并发"]
    sid = await _symbol_id(client, conc["品种代码"])
    await _open(client, sid, conc["方向"], conc["开手数"])

    results = [None, None]

    def worker(idx: int):
        from app.db import get_db
        from services import 仿真 as sim_svc

        with get_db() as conn:
            results[idx] = sim_svc.simulate_order(
                conn, sid, conc["方向"], "平", conc["平手数"]
            )

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    oks = [r for r in results if r and r.get("ok")]
    assert len(oks) == 1, f"只应成交一笔平仓，实际: {results}"
    await _assert_books_clean(client, expect_close_trades=1)
