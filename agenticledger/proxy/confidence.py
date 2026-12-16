"""Descriptive case-level uncertainty. These numbers never select a model."""
from math import sqrt
from statistics import NormalDist

_Z = NormalDist().inv_cdf(0.975)


def wilson(passed, total):
    """Two-sided 95% Wilson score interval, including the all/none boundaries."""
    if not total:
        return None
    p = passed / total
    z2 = _Z * _Z
    center = passed + z2 / 2
    margin = _Z * sqrt(total * p * (1 - p) + z2 / 4)
    return {"low": (center - margin) / (total + z2) if passed else 0.0,
            "high": (center + margin) / (total + z2) if passed < total else 1.0}


def paired_p_value(gains, losses):
    """Exact two-sided McNemar test, using only discordant pairs."""
    n = gains + losses
    if not n or n > 10000:
        return None
    coefficient = tail = 1
    for k in range(1, min(gains, losses) + 1):
        coefficient = coefficient * (n - k + 1) // k
        tail += coefficient
    return min(1.0, (2 * tail) / (1 << n))


def confidence(result):
    total = result["evaluated"]
    gains, losses = result["improvements"], result["regressions"]
    return {"cases": total, "level": 0.95,
            "original": wilson(result["original_passed"], total),
            "replay": wilson(result["replay_passed"], total),
            "gains": gains, "losses": losses, "paired_p_value": paired_p_value(gains, losses)}
