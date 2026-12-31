"""Reduced ordered binary decision diagrams. IDs 0 and 1 are the terminals."""

from functools import cache


class Logic:
    def __init__(self) -> None:
        self.nodes: dict[int, tuple[str, int, int]] = {}
        self.ids: dict[tuple[str, int, int], int] = {}
        self.neg = cache(self._neg)
        self.both = cache(self._both)

    def node(self, name: str, lo: int, hi: int) -> int:
        if lo == hi:
            return lo
        key = name, lo, hi
        n = self.ids.setdefault(key, len(self.ids) + 2)
        self.nodes[n] = key
        return n

    def literal(self, name: str, sense: bool) -> int:
        if name in ("const:i1 true", "const:i1 false"):
            return int(name.endswith("true") == sense)
        return self.node(name, int(not sense), int(sense))

    def _neg(self, x: int) -> int:
        if x < 2:
            return 1 - x
        name, lo, hi = self.nodes[x]
        return self.node(name, self.neg(lo), self.neg(hi))

    def _both(self, x: int, y: int) -> int:
        if x == y or y == 1 or x == 0:
            return x
        if x == 1 or y == 0:
            return y
        a, b = self.nodes[x], self.nodes[y]
        name = min(a[0], b[0])
        xl, xh = a[1:] if a[0] == name else (x, x)
        yl, yh = b[1:] if b[0] == name else (y, y)
        return self.node(name, self.both(xl, yl), self.both(xh, yh))

    def either(self, x: int, y: int) -> int:
        return self.neg(self.both(self.neg(x), self.neg(y)))

    def implies(self, x: int, y: int) -> bool:
        return self.both(x, self.neg(y)) == 0
