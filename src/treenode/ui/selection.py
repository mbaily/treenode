"""The TUI's node selection: a set that remembers the order ids were added
(like the web app's), so e.g. `M` with two selected moves the first one
selected into the second."""

from collections.abc import Iterable, Iterator, MutableSet


class OrderedIdSet(MutableSet[int]):
    def __init__(self, items: Iterable[int] = ()):
        self._d: dict[int, None] = dict.fromkeys(items)

    @classmethod
    def _from_iterable(cls, it: Iterable[int]) -> "OrderedIdSet":
        return cls(it)

    def __contains__(self, x: object) -> bool:
        return x in self._d

    def __iter__(self) -> Iterator[int]:
        return iter(list(self._d))

    def __len__(self) -> int:
        return len(self._d)

    def __repr__(self) -> str:
        return f"OrderedIdSet({list(self._d)})"

    def add(self, x: int) -> None:
        self._d[x] = None

    def discard(self, x: int) -> None:
        self._d.pop(x, None)

    def clear(self) -> None:
        self._d.clear()

    def update(self, *its: Iterable[int]) -> None:
        for it in its:
            for x in it:
                self._d[x] = None

    def intersection_update(self, other: Iterable[int]) -> None:
        keep = set(other)
        self._d = {x: None for x in self._d if x in keep}

    def difference_update(self, other: Iterable[int]) -> None:
        for x in other:
            self._d.pop(x, None)

    def symmetric_difference_update(self, other: Iterable[int]) -> None:
        for x in list(dict.fromkeys(other)):
            if x in self._d:
                del self._d[x]
            else:
                self._d[x] = None
