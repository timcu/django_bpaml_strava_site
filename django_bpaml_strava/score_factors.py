"""
The factors which control how a challenge is scored.

This module must not import models because models.py imports it.
"""
import logging
from collections.abc import Collection
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Self

from django.core.exceptions import ValidationError

logger = logging.getLogger(__name__)


def _factor(help_text: str, *, recommended: float, default: float = 0) -> Any:
    """
    Declare a score factor

    help_text: description to show to users
    recommended: initial value for new challenges
    default: value used for challenges saved before this factor existed. Normally 0 so their scores don't change
    """
    return field(default=default, metadata={"help_text": help_text, "recommended": recommended})


@dataclass(frozen=True, kw_only=True)
class ScoreFactors:
    """
    To introduce a new factor, add one line here and use it in scoring.py. No database migration is required.
    """
    slowdown: float = _factor("penalty in points per second if this run is slower than previous", recommended=1)
    run: float = _factor("score in points for each run up to maximum_runs", recommended=20)
    volunteer: float = _factor("score in points for completing at least one volunteer", recommended=50)
    sandbagging: float = _factor("penalty points (per minute/day) multiplied by slope of line (minutes/day) charting parkrun time vs parkrun date to detect if sandbagging at beginning of competition", recommended=100)
    straight: float = _factor("bonus points if plotted parkrun times vs parkrun date are in a straight line by multiplying against correlation coefficient", recommended=15)
    deviant: float = _factor("penalty points per standard deviation if standard deviation of 1km splits is high which indicates runner is artificially altering there time by slowing down significantly when approaching finish line. Needs Strava. Total points for factors needing Strava cannot be negative", recommended=0.2)
    strava: float = _factor("unused", recommended=0)
    location: float = _factor("bonus points per location for visiting more locations during scored runs and all volunteers", recommended=5)
    negative_split: float = _factor("bonus points per negative split for 1km negative splits in each run. Needs Strava", recommended=3)
    goal: float = _factor("penalty points for each second slower than goal time of fastest run", recommended=1)
    goal_bonus: float = _factor("bonus points for reaching goal time", recommended=30)
    # Default is not 0 because a challenge which counts no runs can't be scored
    maximum_runs: int = _factor("maximum number of runs to be counted in score. If more runs are done then worst runs are discarded from score", recommended=8, default=8)
    influencer: float = _factor("bonus points in each run for finishing next to a first timer. One less for each place further away, "
                                "and for each parkrun the other runner has already done", recommended=15)

    @classmethod
    def recommended(cls) -> Self:
        return cls(**{f.name: f.metadata["recommended"] for f in fields(cls)})

    @classmethod
    def help_texts(cls) -> dict[str, str]:
        return {f.name: f.metadata["help_text"] for f in fields(cls)}

    @classmethod
    def from_dict(cls, dct: dict[str, float]) -> Self:
        """Missing factors get their default. Unknown ones are ignored so a factor can be retired from the code"""
        names = {f.name for f in fields(cls)}
        unknown = dct.keys() - names
        if unknown:
            logger.warning(f"Ignoring unknown score factors {sorted(unknown)}")
        return cls(**{k: v for k, v in dct.items() if k in names})

    def to_dict(self) -> dict[str, float]:
        return asdict(self)

    def with_help_texts(self, names: Collection[str]) -> list[tuple[str, float, str]]:
        """(name, value, help_text) for each factor in names, in the order the factors are declared"""
        return [(f.name, getattr(self, f.name), f.metadata["help_text"]) for f in fields(self) if f.name in names]


def recommended_score_factors() -> dict[str, float]:
    """Default for Challenge.score_factors_json. Migrations refer to this function by name"""
    return ScoreFactors.recommended().to_dict()


def validate_score_factors(value) -> None:
    """Catch typing mistakes when a challenge is edited in a form or the admin site"""
    if not isinstance(value, dict):
        raise ValidationError("Score factors must be a JSON object")
    errors = []
    unknown = value.keys() - {f.name for f in fields(ScoreFactors)}
    if unknown:
        errors.append(f"Unknown score factors: {', '.join(sorted(unknown))}")
    for k, v in value.items():
        # bool is a subclass of int
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            errors.append(f"{k} must be a number")
    maximum_runs = value.get("maximum_runs", 1)
    if not isinstance(maximum_runs, int) or maximum_runs < 1:
        errors.append("maximum_runs must be a whole number, 1 or more")
    if errors:
        raise ValidationError(errors)
