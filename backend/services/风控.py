"""风控尺：超额拦截、账实联查与告警写库。"""
from __future__ import annotations

from app.config import Config
from app.db import rows_to_list

from services import 规则 as rule_svc


def list_alerts(conn, only_open: bool = True) -> list[dict]:
    sql = "SELECT id, 级别, 类别, 摘要, 详情, 已处置, 产生时间 FROM 风控告警"
    if only_open:
        sql += " WHERE 已处置=0"
    sql += " ORDER BY id DESC"
    return rows_to_list(conn.execute(sql))


def raise_alert(conn, level: str, category: str, summary: str, detail: str = "") -> dict:
    conn.execute(
        """INSERT INTO 风控告警 (级别, 类别, 摘要, 详情) VALUES (?,?,?,?)""",
        (level, category, summary, detail),
    )
    aid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    row = conn.execute("SELECT * FROM 风控告警 WHERE id=?", (aid,)).fetchone()
    return {k: row[k] for k in row.keys()}


def dismiss_alert(conn, alert_id: int) -> bool:
    cur = conn.execute("UPDATE 风控告警 SET 已处置=1 WHERE id=?", (alert_id,))
    return cur.rowcount > 0


def check_order_guard(conn, symbol_id: int, offset: str, lots: int, open_lots: int) -> dict:
    max_lots = int(rule_svc.get_rule(conn, "max_lots", str(Config.MAX_POSITION_LOTS)))
    if offset == "开" and open_lots + lots > max_lots:
        return {
            "ok": False,
            "message": f"超过单品种上限 {max_lots} 手（当前 {open_lots}）",
        }
    daily = conn.execute(
        """SELECT COALESCE(SUM(净盈亏),0) s FROM 盈亏日结
           WHERE 交易日 = date('now')"""
    ).fetchone()["s"]
    max_loss = float(rule_svc.get_rule(conn, "max_daily_loss", str(Config.MAX_DAILY_LOSS)))
    if daily < -max_loss:
        return {"ok": False, "message": f"当日亏损已触线 {max_loss}，禁止加仓"}
    return {"ok": True}


def check_simtx_consistency(conn) -> list[dict]:
    """联查成交表与仓位表：开平成交与仓位须一一对应（跨表同票）。

    返回半态问题列表，逐条中文可读；空列表表示账实相符。
    """
    issues = []
    codes = {
        r["id"]: r["代码"] for r in conn.execute("SELECT id, 代码 FROM 品种").fetchall()
    }

    def _label(symbol_id, direction):
        return f"{codes.get(symbol_id, '#' + str(symbol_id))}/{direction}"

    trows = conn.execute(
        """SELECT 品种_id, 方向,
                  COALESCE(SUM(CASE WHEN 开平='开' THEN 手数 END), 0) AS 开手数,
                  COALESCE(SUM(CASE WHEN 开平='平' THEN 手数 END), 0) AS 平手数
           FROM 仿真成交 GROUP BY 品种_id, 方向"""
    ).fetchall()
    prows = conn.execute(
        """SELECT 品种_id, 方向,
                  COALESCE(SUM(手数), 0) AS 仓位手数,
                  COALESCE(SUM(CASE WHEN 状态='已平' THEN 手数 END), 0) AS 已平手数
           FROM 仿真仓位 GROUP BY 品种_id, 方向"""
    ).fetchall()
    tmap = {(r["品种_id"], r["方向"]): r for r in trows}
    pmap = {(r["品种_id"], r["方向"]): r for r in prows}
    for key in sorted(set(tmap) | set(pmap)):
        t = tmap.get(key)
        p = pmap.get(key)
        opened = t["开手数"] if t else 0
        closed = t["平手数"] if t else 0
        booked = p["仓位手数"] if p else 0
        flattened = p["已平手数"] if p else 0
        label = _label(key[0], key[1])
        if opened != booked:
            kind = "有成交无仓位" if opened > booked else "有仓位无成交"
            issues.append(
                {
                    "类型": kind,
                    "品种_id": key[0],
                    "摘要": f"半态：{label} 开仓成交 {opened} 手，仓位簿 {booked} 手——{kind}，开平与仓位未同成同败",
                }
            )
        if closed != flattened:
            kind = "有成交无仓位" if closed > flattened else "有仓位无成交"
            issues.append(
                {
                    "类型": kind,
                    "品种_id": key[0],
                    "摘要": f"半态：{label} 平仓成交 {closed} 手，已平仓位 {flattened} 手——{kind}，开平与仓位未同成同败",
                }
            )
    # 同票联查：开仓成交回执号须在仓位簿有同票行，仓位回执号须在成交簿有同票行
    for r in conn.execute(
        """SELECT t.回执号, t.品种_id, t.方向, t.手数 FROM 仿真成交 t
           WHERE t.开平='开'
             AND NOT EXISTS (SELECT 1 FROM 仿真仓位 p WHERE p.回执号 = t.回执号)"""
    ).fetchall():
        issues.append(
            {
                "类型": "有成交无仓位",
                "品种_id": r["品种_id"],
                "摘要": f"半态：{_label(r['品种_id'], r['方向'])} 开仓成交 {r['回执号']}（{r['手数']}手）在仓位簿无同票仓位——有成交无仓位",
            }
        )
    for r in conn.execute(
        """SELECT p.id, p.回执号, p.品种_id, p.方向, p.手数 FROM 仿真仓位 p
           WHERE p.回执号 IS NOT NULL
             AND NOT EXISTS (SELECT 1 FROM 仿真成交 t WHERE t.回执号 = p.回执号)"""
    ).fetchall():
        issues.append(
            {
                "类型": "有仓位无成交",
                "品种_id": r["品种_id"],
                "摘要": f"半态：{_label(r['品种_id'], r['方向'])} 仓位#{r['id']}（{r['手数']}手）回执号 {r['回执号']} 在成交簿无同票成交——有仓位无成交",
            }
        )
    return issues


def scan_portfolio_risk(conn) -> list[dict]:
    alerts = []
    # 账实联查先行：成交与仓位不同票的半态必须告警，不得误标全敞口绿
    for issue in check_simtx_consistency(conn):
        item = raise_alert(
            conn,
            "拦截",
            "账实半态",
            issue["摘要"],
            "成交表与仓位表未同成同败，请核查开平写口同事务",
        )
        alerts.append(item)
    pos = conn.execute(
        "SELECT 品种_id, SUM(手数) lots FROM 仿真仓位 WHERE 状态='持仓' GROUP BY 品种_id"
    ).fetchall()
    max_lots = int(rule_svc.get_rule(conn, "max_lots", "50"))
    for p in pos:
        if p["lots"] >= max_lots * 0.9:
            item = raise_alert(
                conn,
                "预警",
                "仓位集中",
                f"品种#{p['品种_id']} 持仓 {p['lots']} 手接近上限",
            )
            alerts.append(item)
    float_pnl = conn.execute(
        "SELECT COALESCE(SUM(浮盈),0) s FROM 仿真仓位 WHERE 状态='持仓'"
    ).fetchone()["s"]
    if float_pnl < -20000:
        item = raise_alert(
            conn,
            "预警",
            "浮动亏损",
            f"组合浮亏 {float_pnl:.2f} 元，请减仓",
        )
        alerts.append(item)
    return alerts