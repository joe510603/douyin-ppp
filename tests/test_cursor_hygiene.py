"""每个查询都要关游标（静态审计护栏）

为什么要有这条
--------------
2026-12-14 的重大故障：写库连续 6 小时报 "database is locked"，
弹幕一条都进不了库，而服务活着、网页正常、弹幕还在收 ——
**外面完全看不出异常**。

根因机制：游标不关 → SELECT 语句一直活着 → 连接一直占着读事务；
WAL 模式下别的连接一写，本连接的快照就过期
（SQLITE_BUSY_SNAPSHOT，报出来就是 "database is locked"）
→ 这个连接从此再也写不进去。

光靠一次性的代码改造不够 —— 下次有人新写一个查询又忘了关，
同样的故障会再来一遍。所以这里做**静态审计**：扫源码，
只要发现有「查了但没关」的游标就失败。

放行规则：
  · 查了（fetchall / fetchone）→ 必须关
  · 写操作（INSERT/UPDATE/DELETE）→ 不要求（语句会自己提交）
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 要审的源码范围
TARGETS = [
    ROOT / "app.py",
    *sorted((ROOT / "src").rglob("*.py")),
]

# 测试替身里的假库不算
SKIP_PARTS = ("tests", "scripts")


def _是写操作(call: ast.Call) -> bool:
    """execute() 的第一个参数是不是 INSERT/UPDATE/DELETE/PRAGMA/CREATE"""
    if not call.args:
        return False
    arg = call.args[0]
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        sql = arg.value.lstrip().upper()
        return sql.startswith(
            ("INSERT", "UPDATE", "DELETE", "PRAGMA", "CREATE", "DROP", "ALTER")
        )
    return False


def _用了_fetch(var: str, func: ast.AST) -> bool:
    for node in ast.walk(func):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("fetchall", "fetchone", "fetchmany"):
                if isinstance(node.func.value, ast.Name) and node.func.value.id == var:
                    return True
    return False


def _关了(var: str, func: ast.AST) -> bool:
    for node in ast.walk(func):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        # await close_cursor(X)
        if isinstance(f, ast.Name) and f.id == "close_cursor":
            if node.args and isinstance(node.args[0], ast.Name) \
                    and node.args[0].id == var:
                return True
        # await X.close()
        if isinstance(f, ast.Attribute) and f.attr == "close":
            if isinstance(f.value, ast.Name) and f.value.id == var:
                return True
    return False


def test_没有查了却不关游标的查询():
    bad: list[str] = []
    for path in TARGETS:
        if any(p in path.parts for p in SKIP_PARTS):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as e:
            bad.append(f"{path.name}: 语法错误 {e}")
            continue

        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(func):
                if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                    continue
                tgt = node.targets[0]
                if not isinstance(tgt, ast.Name):
                    continue
                val = node.value
                if not (isinstance(val, ast.Await)
                        and isinstance(val.value, ast.Call)
                        and isinstance(val.value.func, ast.Attribute)
                        and val.value.func.attr == "execute"):
                    continue
                var = tgt.id
                if _是写操作(val.value):
                    continue
                if not _用了_fetch(var, func):
                    continue
                if _关了(var, func):
                    continue
                bad.append(
                    f"{path.relative_to(ROOT)}:{node.lineno}  「{var}」查了但没关游标"
                )

    assert not bad, "这些查询必须关游标（否则会重演 12-14 的写库故障）：\n" + "\n".join(bad)


def test_审计器本身没瞎():
    """把审计器在一个「故意不关」的样本上跑一遍，确认它真能抓出来"""
    sample = """
async def f(self):
    cur = await self._db.execute("SELECT * FROM t")
    rows = await cur.fetchall()
    return rows
"""
    tree = ast.parse(sample)
    func = tree.body[0]
    node = func.body[0]
    var = node.targets[0].id
    assert _用了_fetch(var, func)
    assert not _关了(var, func)
