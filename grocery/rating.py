"""Rating with Bayesian smoothing."""
from __future__ import annotations
from typing import Optional

def rating_score(average: Optional[float], count: Optional[int], prior_mean: float = 4.5, prior_weight: float = 20.0) -> Optional[float]:
    if average is None:
        return None
    count = count or 0
    return (count / (count + prior_weight)) * average + (prior_weight / (count + prior_weight)) * prior_mean

def better_by_rating(a, b, prior_mean=4.5, prior_weight=20.0) -> int:
    """Return 1 if a better, -1 if b better, 0 equal."""
    sa = rating_score(a.get('average'), a.get('count'), prior_mean, prior_weight)
    sb = rating_score(b.get('average'), b.get('count'), prior_mean, prior_weight)
    if sa is None and sb is None: return 0
    if sa is None: return -1
    if sb is None: return 1
    if abs(sa - sb) < 1e-9: return 0
    return 1 if sa > sb else -1
