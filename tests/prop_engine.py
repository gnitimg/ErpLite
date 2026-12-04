from __future__ import annotations

from datetime import date, timedelta
import functools
import inspect
import random
import string
from typing import Any, Callable, Sequence


class Strategy:
    def __init__(self, gen: Callable[[random.Random], Any], shrink_fn: Callable[[Any], list[Any]] | None = None):
        self._gen = gen
        self._shrink = shrink_fn or (lambda _v: [])

    def sample(self, rng: random.Random) -> Any:
        return self._gen(rng)

    def shrink(self, val: Any) -> list[Any]:
        return self._shrink(val)

    def map(self, fn: Callable[[Any], Any]) -> "Strategy":
        return Strategy(lambda rng: fn(self.sample(rng)), lambda _v: [])


def just(val: Any) -> Strategy:
    return Strategy(lambda _rng: val)


def bools() -> Strategy:
    return Strategy(lambda rng: rng.choice([False, True]), lambda v: [False] if v else [])


def ints(lo: int, hi: int) -> Strategy:
    anchor = 0 if lo <= 0 <= hi else lo

    def _shrink(v: int) -> list[int]:
        if v == anchor:
            return []
        cands = [anchor, anchor + (v - anchor) // 2]
        if v > anchor:
            cands.append(v - 1)
        elif v < anchor:
            cands.append(v + 1)
        return [c for c in dict.fromkeys(cands) if lo <= c <= hi and c != v]

    return Strategy(lambda rng: rng.randint(lo, hi), _shrink)


def floats(lo: float, hi: float, decimals: int = 2) -> Strategy:
    def _shrink(v: float) -> list[float]:
        anchor = 0.0 if lo <= 0.0 <= hi else float(lo)
        if abs(v - anchor) <= 10 ** (-decimals):
            return []
        mid = round(anchor + (v - anchor) / 2.0, decimals)
        return [c for c in dict.fromkeys([round(anchor, decimals), mid]) if lo <= c <= hi and c != v]

    return Strategy(lambda rng: round(rng.uniform(lo, hi), decimals), _shrink)


def choices(seq: Sequence[Any]) -> Strategy:
    items = list(seq)
    return Strategy(lambda rng: rng.choice(items), lambda v: items[: items.index(v)] if v in items else [])


def dates(start: date = date(2026, 8, 1), span_days: int = 90) -> Strategy:
    base = ints(0, span_days)
    return Strategy(lambda rng: start + timedelta(days=base.sample(rng)), lambda d: [start + timedelta(days=o) for o in base.shrink((d - start).days)])


def text(min_len: int = 1, max_len: int = 12, alphabet: str = string.ascii_lowercase + string.digits) -> Strategy:
    return Strategy(
        lambda rng: "".join(rng.choice(alphabet) for _ in range(rng.randint(min_len, max_len))),
        lambda s: [s[:k] for k in range(min_len, len(s))],
    )


def lists(elem: Strategy, min_len: int = 0, max_len: int = 6) -> Strategy:
    def _shrink(xs: list[Any]) -> list[list[Any]]:
        out: list[list[Any]] = []
        if len(xs) > min_len:
            mid = len(xs) // 2
            if mid >= min_len:
                out.append(xs[:mid]); out.append(xs[len(xs) - mid :])
            for i in range(len(xs)):
                cand = xs[:i] + xs[i + 1 :]
                if len(cand) >= min_len:
                    out.append(cand)
        for i, item in enumerate(xs):
            for sv in elem.shrink(item)[:2]:
                out.append(xs[:i] + [sv] + xs[i + 1 :])
        return out

    return Strategy(lambda rng: [elem.sample(rng) for _ in range(rng.randint(min_len, max_len))], _shrink)


def tuples(*strats: Strategy) -> Strategy:
    return Strategy(
        lambda rng: tuple(s.sample(rng) for s in strats),
        lambda tv: [tv[:i] + (sv,) + tv[i + 1 :] for i, (s, v) in enumerate(zip(strats, tv)) for sv in s.shrink(v)[:2]],
    )


def one_of(*strats: Strategy) -> Strategy:
    return Strategy(lambda rng: rng.choice(strats).sample(rng))


def _shrink_kwargs(fn: Callable[..., Any], strats: dict[str, Strategy], failing: dict[str, Any]) -> dict[str, Any]:
    cur = dict(failing)
    for _ in range(40):
        improved = False
        for name, strat in strats.items():
            for cand_v in strat.shrink(cur[name]):
                trial = {**cur, name: cand_v}
                try:
                    fn(**trial)
                except Exception:
                    cur, improved = trial, True
                    break
            if improved:
                break
        if not improved:
            break
    return cur


def forall(trials: int = 20, seed: int = 20261203, **strats: Strategy):
    def _decor(fn: Callable[..., Any]):
        sig = inspect.signature(fn)
        kept = [p for p in sig.parameters.values() if p.name not in strats]

        @functools.wraps(fn)
        def _wrapper(*args, **kwargs):
            rng = random.Random(seed)
            for t in range(trials):
                sample = {k: s.sample(rng) for k, s in strats.items()}
                try:
                    fn(*args, **kwargs, **sample)
                except Exception as exc:
                    if not args and not kwargs:
                        min_s = _shrink_kwargs(fn, strats, sample)
                        raise AssertionError(f"Falsified trial={t} seed={seed} counterexample={min_s!r}: {exc}") from exc
                    raise AssertionError(f"Falsified trial={t} seed={seed} input={sample!r}: {exc}") from exc

        _wrapper.__signature__ = sig.replace(parameters=kept)  # type: ignore[attr-defined]
        return _wrapper
    return _decor


def run_state_machine(make_state: Callable[[random.Random], Any], actions: Sequence[Callable[[Any, random.Random], bool]], invariant: Callable[[Any], None], *, steps: int = 12, trials: int = 8, seed: int = 20261203) -> None:
    rng = random.Random(seed)
    for t in range(trials):
        st = make_state(rng)
        trace: list[str] = []
        invariant(st)
        for step in range(steps):
            act = rng.choice(actions)
            try:
                ran = act(st, rng)
                if ran is not False:
                    trace.append(getattr(act, "__name__", str(act)))
                    invariant(st)
            except Exception as exc:
                raise AssertionError(f"StateMachine falsified trial={t} step={step} seed={seed} trace={trace!r}: {exc}") from exc
