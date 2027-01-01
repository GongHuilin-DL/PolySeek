# app/modules/search/tag_expr.py
"""标签布尔表达式：解析 → AST → LanceDB/DataFusion 谓词 + Python 结果层求值。

设计边界（安全护栏，务必保持）：
  * 只输出固定函数模板 array_has_any(tags, [...]) 与 AND / OR / NOT 组合，
    **绝不拼接用户提供的任意 SQL**；标签名一律经 _lit 单引号加倍转义；
  * 词法是白名单式：TAG / AND / OR / NOT / 括号 / 运算符，其余字符一律拒绝；
  * 长度 / 节点数 / 深度 / 标签长度均设硬上限，避免畸形输入拖垮服务；
  * 同一 AST 同时用于【后端 prefilter 谓词】与【UI 结果层过滤】，
    保证两种口径逐字一致（不会出现"服务端放行、前端又筛掉"的错位）。

语法（大小写不敏感的 AND/OR/NOT；符号别名 & && | || ! ~）：
    cat
    cat AND dog
    cat & (dog | "white cat") && !mosaic
    NOT (NodeA | NodeB)
逗号视为 OR 的低配兼容（"卧室, 吊带" 等价于 "卧室 OR 吊带"），
让旧的「标签过滤 (逗号分隔)」输入无需改写即可继续使用。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

MAX_EXPR_LEN = 2000
MAX_TOKENS = 400
MAX_NODES = 200
MAX_DEPTH = 32
MAX_TAG_LEN = 64

# 裸标签：中英文/数字/下划线/连字符/点/斜杠/加号/#，不含空白与运算符字符
_BARE = "[^\\s()&|!~,\";<>=]+"   # 单引号允许出现在标签里，由 _lit 加倍转义
_TOKEN_RE = re.compile(
    rf'''\s*(?:(?P<op>[()&|!~,]|&&|\|\|)|(?P<q>"[^"\n]*"|'[^'\n]*')|(?P<word>{_BARE}))''')

_KEYWORDS = {"AND", "OR", "NOT"}


class TagExprError(ValueError):
    """表达式不合法；由路由层转成 400，不抛 500。"""


@dataclass(frozen=True)
class Node:
    op: str                 # tag | and | or | not
    value: str | None = None
    left: "Node | None" = None
    right: "Node | None" = None

    @property
    def tags(self) -> list[str]:
        if self.op == "tag":
            return [self.value or ""]
        if self.op == "not":
            return self.left.tags if self.left else []
        out = []
        if self.left:
            out += self.left.tags
        if self.right:
            out += self.right.tags
        return list(dict.fromkeys(out))


def _lit(s: str) -> str:
    """SQL 字符串字面量：单引号加倍，杜绝注入（与 compiler._lit 同规则）。"""
    return "'" + str(s).replace("'", "''") + "'"


def tokenize(expr: str) -> list[tuple[str, str]]:
    if not isinstance(expr, str):
        raise TagExprError("表达式必须是字符串")
    if len(expr) > MAX_EXPR_LEN:
        raise TagExprError(f"表达式过长（>{MAX_EXPR_LEN} 字符）")
    out, pos = [], 0
    while pos < len(expr):
        if expr[pos:].strip() == "":
            break
        m = _TOKEN_RE.match(expr, pos)
        if not m:
            raise TagExprError(f"非法字符，位置 {pos}: {expr[pos:pos + 12]!r}")
        pos = m.end()
        if m.group("op"):
            op = m.group("op")
            if op == ",":
                op = "|"          # 逗号兼容：等价于 OR
            elif op == "&&":
                op = "&"
            elif op == "||":
                op = "|"
            elif op == "~":
                op = "!"
            out.append(("OP", op))
        elif m.group("q"):
            out.append(("TAG", m.group("q")[1:-1]))
        else:
            w = m.group("word")
            up = w.upper()
            out.append(("OP" if up in _KEYWORDS else "TAG", up if up in _KEYWORDS else w))
    if len(out) > MAX_TOKENS:
        raise TagExprError(f"表达式 token 过多（>{MAX_TOKENS}）")
    return out


class _Parser:
    def __init__(self, tokens):
        self.t, self.i, self.nodes, self.depth = tokens, 0, 0, 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def take(self):
        v = self.peek()
        self.i += 1
        return v

    def node(self, op, *, value=None, left=None, right=None) -> Node:
        self.nodes += 1
        if self.nodes > MAX_NODES:
            raise TagExprError(f"表达式节点过多（>{MAX_NODES}）")
        return Node(op, value, left, right)

    def parse(self) -> Node:
        n = self.or_expr()
        if self.i != len(self.t):
            raise TagExprError(f"多余内容，位置 {self.i}: {self.t[self.i][1]!r}")
        return n

    def or_expr(self) -> Node:
        n = self.and_expr()
        while self.peek() in (("OP", "|"), ("OP", "OR")):
            self.take()
            n = self.node("or", left=n, right=self.and_expr())
        return n

    def and_expr(self) -> Node:
        n = self.unary()
        while self.peek() in (("OP", "&"), ("OP", "AND")):
            self.take()
            n = self.node("and", left=n, right=self.unary())
        return n

    def unary(self) -> Node:
        if self.peek() in (("OP", "!"), ("OP", "NOT")):
            self.take()
            return self.node("not", left=self.unary())
        kind, val = self.peek()
        if kind == "OP" and val == "(":
            self.take()
            self.depth += 1
            if self.depth > MAX_DEPTH:
                raise TagExprError(f"括号嵌套过深（>{MAX_DEPTH}）")
            n = self.or_expr()
            if self.peek() != ("OP", ")"):
                raise TagExprError("缺少右括号")
            self.take()
            self.depth -= 1
            return n
        if kind == "TAG":
            self.take()
            tag = (val or "").strip()
            if not tag:
                raise TagExprError("标签名不能为空")
            if len(tag) > MAX_TAG_LEN:
                raise TagExprError(f"标签名过长（>{MAX_TAG_LEN}）: {tag[:20]!r}")
            return self.node("tag", value=tag)
        raise TagExprError(f"期望标签或左括号，实际: {val!r}")


def parse(expr: str) -> Node:
    """解析表达式；空串返回 None（调用方据此跳过过滤）。"""
    if expr is None or not str(expr).strip():
        return None
    return _Parser(tokenize(str(expr))).parse()


def compile_expr(node: Node | None) -> str:
    """AST → DataFusion 谓词（不含 is_searchable）。None/空 → ''。"""
    if node is None:
        return ""
    if node.op == "tag":
        return f"array_has_any(tags, [{_lit(node.value)}])"
    if node.op == "not":
        return f"NOT ({compile_expr(node.left)})"
    a, b = compile_expr(node.left), compile_expr(node.right)
    join = " AND " if node.op == "and" else " OR "
    return f"({a}{join}{b})"


def eval_expr(node: Node | None, tags) -> bool:
    """Python 结果层求值；与 compile_expr 布尔语义逐字一致。"""
    if node is None:
        return True
    s = set(tags or [])
    if node.op == "tag":
        return node.value in s
    if node.op == "not":
        return not eval_expr(node.left, s)
    l = eval_expr(node.left, s)
    if node.op == "and":
        return l and eval_expr(node.right, s)
    return l or eval_expr(node.right, s)


def positive_tags(node: Node | None, *, negate: bool = False) -> list[str]:
    """只收集「正极性」标签（NOT 子树里的标签不算）。

    用途：filter 通道用命中率打分、compiler 判断标签是否携带相关性信号。
    若把 NOT 子树标签也算进去，`!mosaic` 的命中行（本来就不含 mosaic）
    会全部得 0 分，退化为按 asset_id 定序等权注入 RRF 噪声。
    """
    if node is None:
        return []
    if node.op == "tag":
        return [] if negate else [node.value or ""]
    if node.op == "not":
        return positive_tags(node.left, negate=not negate)
    return list(dict.fromkeys(positive_tags(node.left, negate=negate)
                              + positive_tags(node.right, negate=negate)))


def describe(node: Node | None) -> dict:
    """给 UI / API 返回可读摘要（不暴露内部实现细节）。"""
    if node is None:
        return {"expr": "", "tags": [], "nodes": 0}
    def count(n):
        if n is None:
            return 0
        return 1 + count(n.left) + count(n.right)
    return {"expr": compile_expr(node), "tags": node.tags, "nodes": count(node)}
