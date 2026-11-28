# -*- coding: utf-8 -*-
"""失败测乙：风控不得把半仓半单误标全敞口绿。

用夹具键「半仓开平」的孤儿成交直接注入事故留痕（有成交无仓位），
风控尺扫描与仿真簿详情必须中文可读地报出半态，而不是一路绿灯。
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


def _inject_orphan_trade(orphan: dict) -> None:
    """把夹具里的孤儿成交直接写库，模拟旧写口事故留下的半态。"""
    from app.db import get_db

    with get_db() as conn:
        row = conn.execute(
            "SELECT id FROM 品种 WHERE 代码=?", (orphan["品种代码"],)
        ).fetchone()
        assert row, f"品种不存在: {orphan['品种代码']}"
        conn.execute(
            """INSERT INTO 仿真成交 (品种_id, 方向, 开平, 手数, 成交价, 手续费, 回执号)
               VALUES (?,?,?,?,?,?,?)""",
            (
                row["id"],
                orphan["方向"],
                orphan["开平"],
                orphan["手数"],
                orphan["成交价"],
                orphan["手续费"],
                orphan["回执号"],
            ),
        )


async def test_halfstate_is_chinese_readable_in_simbook_detail(client):
    await _login(client)
    fix = _halfstate_fixture()
    _inject_orphan_trade(fix["孤儿成交"])

    cons = await client.get("/api/sim/consistency")
    assert cons.status_code == 200
    cj = await cons.get_json()
    assert cj.get("ok") is False, "有成交无仓位的半态下仿真簿详情不得报绿灯"
    items = cj.get("items") or []
    assert items, "半态必须逐条列出"
    text = "；".join(f"{i.get('类型', '')} {i.get('摘要', '')}" for i in items)
    assert "半态" in text, f"半态描述须中文可读: {text}"
    assert "有成交无仓位" in text, f"须点明有成交无仓位: {text}"
    assert fix["孤儿成交"]["品种代码"] in text, f"须点出事故品种: {text}"


async def test_risk_scan_flags_halfstate_instead_of_green(client):
    await _login(client)
    fix = _halfstate_fixture()
    _inject_orphan_trade(fix["孤儿成交"])

    scan = await client.post("/api/risk/scan")
    assert scan.status_code == 200
    flagged = (await scan.get_json()).get("items") or []
    assert flagged, "风控扫描对有成交无仓位半态不得沉默（误标全敞口绿）"

    alerts = await client.get("/api/risk/alerts")
    items = (await alerts.get_json()).get("items") or []
    text = "；".join(
        f"{a.get('级别', '')} {a.get('类别', '')} {a.get('摘要', '')} {a.get('详情') or ''}"
        for a in items
    )
    assert "半态" in text, f"风控告警须中文可读半态: {text}"
    assert "有成交无仓位" in text, f"风控告警须点明有成交无仓位: {text}"
