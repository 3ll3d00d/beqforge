"""The repeatable process: material in, a judged filter and its reasoning out.

A **target** is a curve to be realised; a **strategy** is one way of deriving one. Each is a
first-class citizen — they are run through the same fitter and the same acceptance model, so
their outputs are directly comparable, and any of them may be selected, combined, or all run
at once with the best surviving candidate taken. They disagree usefully, and a disagreement
is evidence about the material rather than a problem to be resolved by picking a favourite.

* **`flatten`** — invert the measured mix response: the shape a good correction produces is
  flat to the bottom of the evidence, and the target is the mix's own deficit against its
  plateau. Needs no model of the rolloff and no `N`/`A` separation, which is the weak link.
* **`counterfactual`** — restore the filtered channels, re-sum, read the deficit off the mix.
  The route for a mix whose sum carries no usable evidence at the bottom because a filtered
  channel sits far under the mains there.
* **`parametric`** — `identify_rolloff` on the mono mix and invert the fitted rolloff.
  The soft-hinge route; the only one that can produce an exact closed-form inversion, when the
  alignment is representable.

`flatten` is validated only on modern, bass-rich material. On a sparse or old mix, flattening
would lift the noise floor with the content, and nothing in the target itself objects — that
is what the evidence pricing is for. `diagnose`'s band tracking sets the noise floor below
which `flatten` holds its boost flat, and its level-independence test is diagnostic only;
identification is not on the path to a target except through `parametric`.

Candidates are judged by `accept.assess` and the survivors ranked. The ranking is deliberately
shallow — the acceptance model does the work, and a scalar score that could overrule it would
reintroduce exactly the aggregate-blindness R1 exists to defeat.
"""

import dataclasses
import logging
import math
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import scipy.fft

from beqforge import DESIGN_GRID, BiquadSpec, cache
from beqforge.accept import (
    AcceptParams,
    Verdict,
    assess,
    overlift_bar_db,
)
from beqforge.dc_offset import dc_steps
from beqforge.design import DesignMethod, DesignParams, design
from beqforge.diagnose import (
    DiagnoseParams,
    Diagnosis,
    diagnose,
    mean_spectrum,
    plateau_reference,
    smooth_unexcluded,
    supported_mix_change,
    unexcluded,
)
from beqforge.extraction import Envelopes, ExtractionParams, extract
from beqforge.filters import (
    FIT_STATS,
    Ceiling,
    FitRequest,
    FitStats,
    Realisation,
    biquad_sos,
    correction_band_hz,
    fit_near_equal_all,
    magnitude_db,
    publication_filters,
    unstable_sections,
)
from beqforge.identify import Identification, IdentifyParams, identify_rolloff
from beqforge.material import (
    LFE_GAIN,
    MAIN_GAIN,
    Material,
    PlaybackParams,
    bass_managed_sum,
)
from beqforge.verify import (
    Correction,
    Unfiltered,
    device_waveform,
    house_curve_db,
    measure_unfiltered,
    verify,
    waveform_peak,
)

logger = logging.getLogger(__name__)


class Timings:
    """Wall time per stage, so a slow run can be diagnosed instead of guessed at.

    Kept as plain seconds against ordered labels rather than anything cleverer: the question
    it has to answer is "which stage is the budget", and the answer has always been one stage.
    """

    def __init__(self) -> None:
        self.stages: list[tuple[str, float]] = []
        self.details: dict[str, float] = {}
        self._started = time.perf_counter()
        self.elapsed_s: float = math.nan

    @contextmanager
    def stage(self, label: str):
        started = time.perf_counter()
        try:
            yield
        finally:
            self.stages.append((label, time.perf_counter() - started))

    @contextmanager
    def detail(self, label: str):
        """Time part of a stage, summed per label; never counted in `total_s`.

        What judging is spent on (verify, headroom, assess) sits inside each `judge/…` stage,
        so it is kept apart rather than nested, where it would be counted twice.
        """
        started = time.perf_counter()
        try:
            yield
        finally:
            self.details[label] = (
                self.details.get(label, 0.0) + time.perf_counter() - started
            )

    def finish(self) -> "Timings":
        """Stamp the run's wall time; what the stages do not cover becomes visible."""
        self.elapsed_s = time.perf_counter() - self._started
        return self

    @property
    def total_s(self) -> float:
        """The sum of the timed stages — not the run's wall time, see `elapsed_s`."""
        return sum(seconds for _, seconds in self.stages)

    @property
    def unattributed_s(self) -> float:
        """Wall time no stage accounts for: cache I/O and hashing, blockers, references."""
        return self.elapsed_s - self.total_s


PUBLISH_FS = 96000.0
_GRID_OCTAVES = math.log2(400.0 / 3.0)
"""Span of `DESIGN_GRID`, so a width in octaves becomes a count of points."""


@dataclass(frozen=True, slots=True)
class PipelineParams:
    """Everything the run may vary, in one place so a refinement is one edit."""

    diagnose: DiagnoseParams = field(default_factory=DiagnoseParams)
    extraction: ExtractionParams = field(default_factory=ExtractionParams)
    identify: IdentifyParams = field(default_factory=IdentifyParams)
    accept: AcceptParams = field(default_factory=AcceptParams)
    realisation: Realisation = field(default_factory=Realisation)
    playback: PlaybackParams = field(default_factory=PlaybackParams)
    """Sub-feed model used for playback verification and clipping measurement."""

    strategies: tuple[str, ...] = ("flatten", "counterfactual", "parametric")
    """Which target-derivation strategies to run, by name (see `STRATEGIES`).

    All of them by default. They cost a fit each, and they disagree in ways that say something
    about the material, so the default is to hear from all of them and let the acceptance
    model choose."""

    flatten_settled_octaves: float = 0.33
    """How long the deficit must stay shut before the correction is called over.

    A third of an octave. The material wobbles around its own plateau by several dB (§6.4), so
    a single point under the floor is roughness, not the end of the correction."""

    flatten_deficit_floor_db: float = 0.5
    """Deficit below which `flatten`'s correction is over, scanning upward from the bottom.

    This replaces `flatten_reference_hz`, which was 40.0 and justified as "above the knee,
    below bass management" — the same sentence that justified the 22-35 Hz channel reference
    §3.1 had to remove, on the strategy that produces every accepted filter. `flatten` now
    levels the mix against the mix's **own plateau** (`plateau_reference`) and stops where its
    own deficit stops, so neither the level nor the extent is a constant.

    A fixed 40 Hz sat inside the plateau of every mix it was tried on, so it was not yet wrong
    — but only narrowly on some, and a mix with a knee near 50 Hz would have been levelled
    inside its own rolloff.

    Scanning **upward from the bottom** and taking the first crossing is what keeps the
    high-frequency fall out of the target. Referenced to a plateau level rather than to a
    point, the mix drops back below that level above the plateau's top — by construction —
    and a deficit computed over the whole band would read that fall as something to correct.
    The correction is the *first* region, not every region."""

    flatten_taper_ratio: float = 1.25
    """How far above the anchor the target is tapered to nothing, as a frequency ratio.

    A quarter of an octave. Wide enough that the transition is smooth against a 400-point
    log grid, narrow enough that it does not reach down into the correction."""

    restore_caps_db: tuple[float, ...] = (25.0, 35.0, 45.0, 50.0)
    """Ceilings on the counterfactual restoration, one candidate each.

    A sweep rather than a choice: how far a channel's attenuation can be inverted before it
    is inverting something that is not a filter is exactly what is not known in advance, and
    the acceptance model is better placed to reject the wrong ones than a prior is.

    The sweep runs to 50 dB because that is where a very heavily attenuated channel's own
    measured attenuation runs out: smaller caps can leave the restored mix still falling too
    steeply for the acceptance model (`max_tilt_db_per_octave`), while beyond 50 dB every cap
    produces the identical target, so the top of the sweep is a natural stop, not an arbitrary
    one. Cheap to try even where it does nothing: a cap whose target matches an earlier one is
    deduplicated before fitting."""

    max_sections: int = 4
    """Ceiling on biquads a fit may spend, escalated from 1 up to this (`_tiers`).

    Raising it to `BIQUAD_BUDGET` (10, designer-interface.md v1.0 §5) was tried on the theory
    that a title exhausting 4 sections without settling was budget-starved rather than
    shape-limited. It was not: the extra sections were spent, and the candidate failed the same
    comparative checks anyway ("still falls ... under-corrected; corrected level outside the
    window" is not a section-count problem). Every other candidate hit its identical wall at
    whatever section count it tried. Cost was out of proportion to that answer — an order of
    magnitude more time and optimiser runs for the same abstention.

    Reverted rather than left at 10 and merely undocumented: a search-cost ceiling that costs
    14x on exactly the titles it was meant to help, for no change in outcome, is not a free
    knob to leave turned up on the chance some other title differs. The actual gap this
    exposed is in what `flatten`/`counterfactual` construct as targets — a corrected level
    the acceptance window can hold and a slope it can defend at once — not in how many
    sections are on offer to fit whatever target they hand the optimiser."""

    max_target_boost_db: float | None = None
    """A ceiling on every strategy's target, applied with the evidence's (`priced_by_evidence`).

    Never set by the server: a request's `max_boost` adjustment (contract 1.5, `beqforge.adjustments`) sets it for that
    request only. None, the default, is no ceiling beyond the evidence's, so no answer moves without one."""

    parametric_max_boost_db: float = 20.0
    """Total parametric correction cap, used to place its protective high-pass.

    Separate from max_gain_db, the per-section bound shared by every fitter.
    """

    residual_target_db: float = 0.5
    max_gain_db: float = 26.0
    """The fitter's per-*section* gain bound (§5.1), not a bound on any target.

    Realisability, not evidence: no BEQ should publish a section gain like this regardless of
    what a target asks for — `gain_headroom_db`'s note on `DesignParams` is the precedent,
    "a fit allowed 45 dB used it, expressing a correction under 5 dB above 10 Hz as a 3 Hz
    shelf". It used to also clip `flatten`'s target directly, standing in for evidence the
    target-construction step didn't have. Now that it does (`confidence_z`, below), the two
    roles were separated rather than left doubled up under one name: this dial no longer
    limits how much correction `flatten` may propose, only how much gain any single realised
    section may carry once fitting is done."""

    confidence_z: float = 1.645
    """How many bootstrap standard errors of margin a bin must clear before `flatten` trusts
    it (§4.1). This multiplier has no calibrated coverage guarantee.

    Replaces a flat `noise_margin_db`. That constant could not distinguish 1,300 loud frames
    drawn from hundreds of separate scenes from 11 that are each their own isolated instant —
    both got the same 12 dB haircut. `Envelopes.margin_se_db` is a block bootstrap over
    exactly that evidence (contiguous runs, not raw frames, because a 50%-overlapping frame
    pair is not two independent observations), so the ceiling now tightens where the estimate
    itself is shaky and relaxes where it is not, per bin per title, instead of asserting one
    number for every extraction. Where the evidence is solid the derived ceiling comes out
    looser than the old flat one; where a title has almost none (a handful of independent
    loud events) the standard error runs several times larger than elsewhere and the ceiling
    tightens accordingly without being told to.

    Missing or deliberately omitted measurements license no boost."""

    fit_seeds: tuple[int, ...] = (0,)
    """Seeds the fit is repeated from at each section count and split.

    One. `fit_to_biquads` warns that the objective is multimodal and that results "vary by an
    order of magnitude between seeds" — but that was measured on the *parametric* route's
    targets, a high-order rolloff terminated by a much lower-order protective filter spanning
    100 dB. The targets that produce every accepted filter are `flatten`'s, and on those a
    second seed bought little enough to be measurable (AGENTS.md's performance notes). That was
    measured when `flatten`'s targets were held under 26 dB by a fixed dial; `confidence_z`
    lets a well-supported title's target run past that, and single-seed fitting has not been
    re-measured against the larger, less "gentle" targets that implies — worth checking
    before trusting it on a title whose confidence-derived ceiling sits well above 26 dB.

    It remains the first thing to put back if a title starts producing a filter that looks
    wrong, which is why it is a parameter rather than a literal."""

    lowest_frequency_hz: float = 5.0
    """Lowest frequency a section may be *placed* at — the evidence floor of `_fit_all`.

    Not a band: one edge, and the only one `correction_band_hz` does not derive. Its own
    docstring gives the reason it cannot be — a section below the lowest measured frequency has
    its corner and Q fitted against nothing, and unbounded the fit does exactly that, once
    returning a 3.22 Hz shelf at +45 dB to express a correction under 5 dB above 10 Hz.

    5.0 to match `DesignParams.lowest_frequency_hz`, which is the same quantity on the
    parametric path and was the only place it was named. Unifying them is the improvement here;
    the value itself is still a prior, and a loose one in both directions. The analysis stages
    measure from 4.0 Hz (`DiagnoseParams.band_hz`, `ExtractionParams.band_hz`), so 5.0 is
    *tighter* than the evidence and forgoes a band that was observed. `noise_floor_hz` would be
    tighter still and is title-derived, which is what §2.1 asks for — but `flatten` deliberately
    holds its target flat below that floor, so clamping placement there too would change what
    the fitter is allowed to realise and not merely where it may look. That belongs with the
    noise-floor work, not here."""

    residual_band_hz: tuple[float, float] = (5.0, 200.0)
    """Band the fit's residual is scored over — wider than any placement, on purpose.

    `_fit_structure` states the rule: evaluate wide, place narrow. A fit scored only where the
    correction is lets a section drift upward to where nothing penalises it, which once put a
    +15.2 dB peak at 378 Hz into a bass correction. Named here rather than left a literal
    because `_fit_all` now has to guarantee it contains every derived placement band, and a
    constant it cannot see is one it cannot check."""

    fit_tolerance_db: float = 0.5
    """The yardstick `TargetFit.within_tolerance` is stated against. Reporting only: it decides
    nothing, and is reported beside the share it produced so a reader never has to assume it."""

    verify_floor_hz: float = 5.0
    """Lowest frequency any result is judged at; the tracking floor may raise it.

    The top of the judged band is not a setting: it is the deficit's first settled end, widened
    to at least `AcceptParams.min_judge_octaves` above the floor (`_judged_top_hz`). It was
    `max(45 Hz, anchor)`, which judged a correction ending at 15 Hz out to 45 Hz and diluted
    every shape check with an octave and a half of untouched passband (T6)."""

    judge_from_content_edge: bool = False
    """Opt-in: start the judged band at the content edge, not the tracking floor.

    The content edge (`content_edge_hz`) is the lowest frequency down to which the title's
    loud-quiet contrast licenses the whole deficit. Below a steep filter's edge the priced
    target already falls into the quiet floor with the programme, and the shape clauses
    judged there reject that fall as a cliff — so the default declines almost every steep
    filter even where most of it is recoverable. With this on, the shape clauses judge only
    above the edge, and below the judged band a cascade may boost no more than contrast
    licenses (plus `AcceptParams.level_tolerance_db`).

    Off by default because it trades something that cannot yet be judged without listening:
    it recovers 17 of 18 noise-floored steep injections against 2, but where loud scenes stand
    clear of a floor that dominates on average it lifts that floor too — up to 17 dB on
    injected real titles — and the frozen protocol's `steep_leakage` is then accepted where it
    abstained. TODO.md's "Fresh validation protocol and steep-filter policy" has the measurements."""

    exclude_bands_hz: tuple[tuple[float, float], ...] = ()
    """Authored intervals omitted from evidence, with zero requested correction.

    References and smoothing use separate contiguous segments. Diagnosis, extraction,
    identification, all strategies and verification share these omissions. A fragmented
    judged interval cannot establish a continuous correction and causes explicit abstention.
    A smooth fitted cascade may still act inside an omission; zero is the target, not a
    guarantee that an arbitrary authored interval can be preserved exactly by biquads."""


@dataclass(frozen=True, slots=True)
class Headroom:
    """A clipping measurement qualified by its signal, gain and device assumptions."""

    offset_db: float
    peak: float | None
    playback: PlaybackParams
    realisation: Realisation
    analysis_fs: float
    unavailable_reason: str | None = None
    full_scale: float = 1.0

    def summary(self) -> str:
        if self.unavailable_reason is not None:
            return f"gain reduction unavailable ({self.unavailable_reason})"
        if self.offset_db >= 0:
            return "no gain reduction needed for the assumed sub-feed model"
        return f"needs {-self.offset_db:.1f} dB gain reduction for the assumed sub-feed model"

    def assumptions(self) -> str:
        device = self.realisation
        return (
            f"{self.playback.description()}; bass management at {self.analysis_fs:g} Hz; "
            f"published BEQ at {device.fs:g} Hz, fixed-point "
            f"{device.integer_bits}.{device.coefficient_bits - device.integer_bits}; "
            "unity full scale, extraction bandwidth only, ring-out retained, 16x interpolated peak"
        )


@dataclass(frozen=True, slots=True)
class Candidate:
    """One design and everything known about it."""

    label: str
    filters: list[BiquadSpec]
    target_db: np.ndarray
    fit_error_db: float
    correction: Correction
    verdict: Verdict
    optimiser_filters: list[BiquadSpec] = field(default_factory=list)
    """Full-precision fit, retained only for diagnostics and its residual."""

    method: DesignMethod | None = None
    effective_params: str | None = None
    """Effective strategy settings used to derive the proposal, for reproducibility."""

    target_notes: tuple[str, ...] = ()
    """What bounded the target, if anything.

    §4.1 argues a limit that binds is a signal and not merely a limit — a correction whose
    shape is being set by the noise floor or by a boost cap says the title is in the marginal
    regime. Nothing recorded that, so a target held flat by the guard and one that genuinely
    flattened out looked identical in the output.
    """

    unpriced_target_db: np.ndarray | None = None
    """The target before `priced_by_evidence` clipped it, if any (§14.1).

    `None` for a caller-supplied candidate with no target — the same convention
    as `Proposal.unpriced_target_db`, which this is carried through from unchanged. Exists so a
    reader can see how much the evidence ceiling removed, which `verdict.recovered_fraction`
    states as a ratio but this states as the curve itself.
    """

    headroom: Headroom | None = None
    """Exact playback assumptions and measured peak, absent for legacy/caller-built candidates."""

    @property
    def peak_gain_db(self) -> float:
        """Peak filter magnitude, distinct from clipping cost on the sub feed."""
        if self.headroom is None:
            return float(
                np.max(
                    magnitude_db(
                        biquad_sos(self.filters, PUBLISH_FS), DESIGN_GRID, PUBLISH_FS
                    )
                )
            )
        device = self.headroom.realisation
        sos = device.quantise(biquad_sos(publication_filters(self.filters), device.fs))
        return float(np.max(magnitude_db(sos, DESIGN_GRID, device.fs)))

    @property
    def mv_adjust_db(self) -> float:
        """Legacy name for peak filter gain; never a master-volume/headroom requirement."""
        return self.peak_gain_db

    correction_support_score: float = math.nan
    """Boost-weighted relative precision of temporal contrast; uncalibrated.

    Missing evidence is unavailable, not maximal. This measures the proposed correction,
    not how much of an assumed original deficit it recovers or whether mastering caused it.
    """

    @property
    def confidence(self) -> float:
        """Compatibility alias for correction_support_score; no probability interpretation."""
        return self.correction_support_score

    evidence_excess: "EvidenceExcess | None" = None
    """How far the published cascade boosts past what contrast licenses. Record-only."""

    target_fit: "TargetFit | None" = None
    """How closely the cascade that will play matches its target. Reported, never gated."""

    fit_options: tuple[dict, ...] = ()
    """Every fit `_choose_fit` had for this candidate, in the order it judged them. Record-only
    (TODO 34): each has its `sections`, `error_db`, whether it is the fitter's `answer` and
    whether it was `kept`; one that was judged also has `passed`, `failures`, `margins` and
    `lift_db`, so a threshold change can be scored from the record, which fit it would keep
    included. Empty for a candidate built outside `run`."""


@dataclass(frozen=True, slots=True)
class TargetFit:
    """The published, quantised cascade against the target it was fitted to (TODO 14).

    What the designer response reports as `residual_db` and its 1.3 companions. Not
    `fit_error_db`, which is the fitter's objective: the larger of target error and
    quantisation change, or pure target error after pruning, over the optimiser's raw
    parameters. This is one quantity on the transfer that plays — canonical rounding, then the
    device's coefficients at its own rate — over the band the fit was scored on, on the design
    grid. A small error says the cascade does what it was asked; it does not say the target
    was right ("Never trust a residual").
    """

    band_hz: tuple[float, float]
    """The band the fit was scored on and this was measured over."""
    max_error_db: float
    """Largest absolute error inside `band_hz`."""
    at_hz: float
    over: bool
    """True when the cascade boosts more than the target at `at_hz`."""
    rms_db: float
    """RMS error weighted by the boost the target asks for, the weighting the evidence score
    uses; NaN when the target asks for no boost inside `band_hz`."""
    within_tolerance: float
    """Share of that requested boost within `tolerance_db` of the target; NaN as `rms_db`."""
    tolerance_db: float


def target_fit(
    filters: list[BiquadSpec],
    target_db: np.ndarray,
    realisation: Realisation,
    band_hz: tuple[float, float],
    tolerance_db: float,
) -> TargetFit | None:
    """Measure `TargetFit`; `None` when unstable (no steady-state gain) or nothing to measure.

    `filters` are the published ones. Exclusions are not masked: the target asks for zero
    correction there and the fit is scored there too.
    """
    if filters and unstable_sections(filters, realisation):
        return None
    inside = (DESIGN_GRID >= band_hz[0]) & (DESIGN_GRID <= band_hz[1])
    if not inside.any() or not np.isfinite(target_db[inside]).all():
        return None
    gain = (
        magnitude_db(
            realisation.quantise(biquad_sos(filters, realisation.fs)),
            DESIGN_GRID,
            realisation.fs,
        )
        if filters
        else np.zeros_like(DESIGN_GRID)
    )
    error = (gain - target_db)[inside]
    worst = int(np.argmax(np.abs(error)))
    weight = np.maximum(target_db[inside], 0.0)
    total = float(weight.sum())
    if total > 0:
        rms = math.sqrt(float(np.sum(weight * error**2)) / total)
        # met over met plus missed, not over `total`: bins with no weight still change how
        # numpy pairs up a sum, so the met share alone can round above it (A Quiet Place
        # Part II, 1.0000000000000002), and the contract wants [0, 1]
        close = np.abs(error) <= tolerance_db
        met = float(np.sum(weight[close]))
        within = met / (met + float(np.sum(weight[~close])))
    else:
        rms = within = math.nan
    return TargetFit(
        band_hz=(float(band_hz[0]), float(band_hz[1])),
        max_error_db=float(abs(error[worst])),
        at_hz=float(DESIGN_GRID[inside][worst]),
        over=bool(error[worst] > 0),
        rms_db=rms,
        within_tolerance=within,
        tolerance_db=tolerance_db,
    )


@dataclass(frozen=True, slots=True)
class EvidenceExcess:
    """Boost the cascade that will play delivers beyond the evidence ceiling (E9).

    Pricing caps the *target* at the contrast ceiling; the fit only approximates the target,
    so nothing had said whether the filter itself stays under it. Measured on the exact
    published, quantised device response — the transfer that plays, not a before/after
    spectrum, which would add estimator and transient effects — against
    `contrast_ceiling_db`, over the design grid inside the analysed band. Below or above
    that band nothing was measured, so it is left out rather than read as zero licence.

    Record-only: nothing gates on it. A biquad cannot always realise zero at one unsupported
    bin inside a region of positive gain, so a gate would need a stated realisation
    allowance first. The grid resolves about 57 points an octave, well inside the narrowest
    section `max_q` allows.
    """

    max_db: float
    """Largest excess outside exclusions, dB; 0 or less when the cascade stays under."""
    at_hz: float
    width_octaves: float
    """Contiguous width of positive excess around the largest, octaves."""
    integrated_db_octaves: float
    """Positive excess integrated over log-frequency outside exclusions, dB·octaves."""
    unsupported_at_max: bool
    """Whether the largest excess sits on a bin the evidence licenses no boost at all."""
    excluded_max_db: float = math.nan
    """Largest boost inside authored exclusions, where the licence is zero by definition."""


def evidence_excess(
    filters: list[BiquadSpec],
    realisation: Realisation,
    ceiling_db: np.ndarray,
    measured_hz: tuple[float, float],
    exclude_bands_hz: tuple[tuple[float, float], ...] = (),
) -> EvidenceExcess | None:
    """Measure `EvidenceExcess`; `None` when unstable (no steady-state gain) or unmeasured."""
    if filters and unstable_sections(filters, realisation):
        return None
    measured = (DESIGN_GRID >= measured_hz[0]) & (DESIGN_GRID <= measured_hz[1])
    if not measured.any():
        return None
    gain = (
        magnitude_db(
            realisation.quantise(biquad_sos(filters, realisation.fs)),
            DESIGN_GRID,
            realisation.fs,
        )
        if filters
        else np.zeros_like(DESIGN_GRID)
    )
    excess = gain - ceiling_db
    kept = unexcluded(DESIGN_GRID, exclude_bands_hz)
    inside = measured & kept
    excluded = measured & ~kept
    excluded_max = float(np.max(gain[excluded])) if excluded.any() else math.nan
    if not inside.any():
        return EvidenceExcess(
            math.nan, math.nan, 0.0, 0.0, False, excluded_max_db=excluded_max
        )
    worst = int(np.flatnonzero(inside)[np.argmax(excess[inside])])
    positive = inside & (excess > 0)
    width = 0.0
    if positive[worst]:
        low = high = worst
        while low > 0 and positive[low - 1]:
            low -= 1
        while high < len(DESIGN_GRID) - 1 and positive[high + 1]:
            high += 1
        width = float(np.log2(DESIGN_GRID[high] / DESIGN_GRID[low]))
    octaves = np.log2(DESIGN_GRID)
    over = np.where(inside, np.maximum(excess, 0.0), 0.0)
    integrated = float(np.sum((over[1:] + over[:-1]) / 2 * np.diff(octaves)))
    return EvidenceExcess(
        max_db=float(excess[worst]),
        at_hz=float(DESIGN_GRID[worst]),
        width_octaves=width,
        integrated_db_octaves=integrated,
        unsupported_at_max=bool(ceiling_db[worst] <= 0.0),
        excluded_max_db=excluded_max,
    )


@dataclass(frozen=True, slots=True)
class Report:
    """The whole run."""

    material: Material
    diagnosis: Diagnosis
    identification: Identification | None
    candidates: list[Candidate]
    timings: Timings
    fit_stats: FitStats
    accept: AcceptParams = field(default_factory=AcceptParams)
    """The model the candidates were judged by — `accepted` needs the shape that was asked for."""

    evidence_notes: tuple[str, ...] = ()
    """Measurement limitations and abstention reasons, including runs with no candidates."""

    ranking_tie_db: float = 0.25
    """Flatness difference below which two candidates are the same answer (`accepted`).

    Inside it, the strategy listed first in `STRATEGIES` wins (TODO 32). Candidates whose
    departures differ by a few hundredths of a dB are genuinely tied, since the measure's own
    scatter is far larger, and preferring the lower number would be preferring noise.
    Candidates that differ by a clear margin are not a tie at all."""

    mix_reference_db: float = math.nan
    """Median level of the mix's own plateau: what every deficit is measured against."""

    mix_plateau_hz: tuple[float, float] = (math.nan, math.nan)
    """Where that plateau is. NaN when the mix has none, which is itself a blocker."""

    judged_band_hz: tuple[float, float] | None = None
    """The band every candidate's corrected curve was judged over; `None` if never set."""

    blockers: tuple[str, ...] = ()
    """Why the run abstained before proposing anything — also in `evidence_notes`, where they
    come last. Kept apart so a decline can lead with its reason."""

    @property
    def accepted(self) -> Candidate | None:
        """The best of the candidates the acceptance model let through.

        Deliberately shallow: the acceptance model does the work, and a scalar score that
        could overrule it would reintroduce exactly the aggregate-blindness R1 exists to
        defeat. This only orders candidates already through it.

        Ranked on `Correction.departure_db` against the shape that was *requested* — so a run
        asking for a house curve is not handed the flattest candidate — then, within
        `ranking_tie_db`, on the strategy's place in `STRATEGIES` (`_strategy_rank`). It was ranked on `wobble_db`, which is the statistic the
        flatness clause judges but the wrong one to choose *between* passing candidates: it is
        blind to level and tilt, which acceptance admits across a wide range, and the margins it
        decided on were a fraction of a dB in a quantity whose own scatter is several dB. That
        could prefer a candidate several dB above plateau to one a fraction of a dB below it,
        for a hair less wobble and one fewer section.
        """
        passing = [c for c in self.candidates if c.verdict.passed]
        if not passing:
            return None
        wanted = self.accept.target_tilt_db_per_octave
        flattest = min(c.correction.departure_db(wanted) for c in passing)
        # every candidate indistinguishable from the flattest, then the first strategy's
        tied = [
            c
            for c in passing
            if c.correction.departure_db(wanted) <= flattest + self.ranking_tie_db
        ]
        return min(tied, key=lambda c: _strategy_rank(c.label))


def _strategy_rank(label: str) -> int:
    """Where a candidate's strategy stands in `STRATEGIES`; an unknown one last.

    `Report.accepted` breaks a flatness tie on this, a fixed order, and not on anything the fit
    produced (TODO 32). The tie used to go to the fewest sections (R3's parsimony), but how
    many sections a near-equal fit comes back with turns on the last digits of the arithmetic:
    a few thousandths of a dB on every target moved 28 Years Later between its parametric and
    flatten candidates, under 0.1 dB apart, as one came back with two sections or three. Over
    the steep injected variants and the real titles at three such offsets, this order flipped
    8 winners in 93 where the section count flipped 14 (18 and 28 with `--content-edge`), and
    in the default mode every flip left is a verdict's, not the ranking's. The reverse order
    flipped 15 (23). Within one strategy (the counterfactual's depths) `min` keeps
    the order its proposals were made in."""
    names = list(STRATEGIES)
    name = label.split("/", 1)[0]
    return names.index(name) if name in names else len(names)


@dataclass(frozen=True, slots=True)
class Proposal:
    """One strategy's suggestion: a curve to fit, or a cascade already known exactly."""

    label: str
    target_db: np.ndarray | None = None
    filters: list[BiquadSpec] | None = None
    residual_db: float = 0.0
    method: DesignMethod | None = "non_parametric"
    effective_params: str | None = None
    notes: tuple[str, ...] = ()
    """What bound this target, if anything. Carried through to the `Candidate`."""

    unpriced_target_db: np.ndarray | None = None
    """`target_db` before `priced_by_evidence` clipped it to the measured margin (§14.1).

    `None` whenever `target_db` is — a strategy that builds no target has nothing to have
    clipped. Carried through so `recovered_fraction` and a reader can both see how much the
    evidence ceiling removed, which `target_db` alone cannot show once it has been clipped."""


def _deficit_anchor(
    grid: np.ndarray,
    deficit_db: np.ndarray,
    params: "PipelineParams",
    plateau_hz: tuple[float, float],
) -> float:
    """Find the first sustained end of the low-frequency mix deficit.

    Scan upward from the first deficit and require a settled run below the floor;
    this anchors the target taper without following unrelated high-frequency shape.
    """
    keep = unexcluded(grid, params.exclude_bands_hz)
    over = (deficit_db >= params.flatten_deficit_floor_db) & keep
    if not over.any():
        # nothing to correct anywhere; the caller discards the proposal on max() < 1 dB
        return float(plateau_hz[0])
    run = max(1, round(len(grid) * params.flatten_settled_octaves / _GRID_OCTAVES))
    first = int(np.argmax(over))
    settled = np.convolve(
        ((~over & keep)[first:]).astype(float), np.ones(run), mode="valid"
    )
    closed = np.flatnonzero(settled >= run)
    if closed.size:
        return float(grid[first + int(closed[0])])
    # A deficit that never settles ends at the plateau's lower edge.
    return float(plateau_hz[0])


def _taper(freqs: np.ndarray, reference_hz: float, ratio: float) -> np.ndarray:
    """Raised cosine falling from 1 at `reference_hz` to 0 at `reference_hz * ratio`.

    In log-frequency, and raised cosine rather than linear, so the target has a continuous
    derivative where it stops as well as a continuous value. A fit is scored on the target it
    is handed; anything the target does that a biquad cascade cannot follow is charged to the
    cascade's residual and read as a bad fit.
    """
    position = np.log2(np.asarray(freqs) / reference_hz) / math.log2(ratio)
    return 0.5 * (1.0 + np.cos(math.pi * np.clip(position, 0.0, 1.0)))


def evidence_notes(envelopes, z: float) -> list[str]:
    """Keep absent and failed measurements visible even when no proposal survives."""
    states = envelopes.evidence_states(z)
    return [
        f"correction evidence: {int(np.sum(states == state))} bins {state}; no boost licensed"
        for state in ("failure", "unavailable", "omitted")
        if np.any(states == state)
    ]


def correction_evidence_score(target: np.ndarray, envelopes, z: float) -> float:
    """Boost-weighted relative precision of temporal contrast, conditional on its assumptions.

    Scale-free: recovering half a deficit is not half as credible. No request or missing
    precision supplies no score; missing bins contribute zero. Not a probability, and not
    a mastering classifier. Fit residual, recovered fraction and level invariance are absent.
    """
    weight = np.maximum(target, 0)
    if not np.isfinite(weight).all() or weight.sum() <= 0:
        return math.nan
    margin = envelopes.margin_db
    se = envelopes.margin_se_db
    quality = np.zeros_like(margin)
    if se is not None:
        valid = np.isfinite(margin) & (margin > 0) & np.isfinite(se)
        quality[valid] = np.clip(1 - z * se[valid] / margin[valid], 0, 1)
        quality[envelopes.boost_ceiling(z) <= 0] = 0
    on_grid = np.interp(DESIGN_GRID, envelopes.freqs, quality, left=0, right=0)
    return float(np.sum(weight * on_grid) / weight.sum())


def _flat_deficit(material: Material, params: "PipelineParams"):
    """The mix against its own plateau: spectrum, reference, smoothed deficit and its anchor.

    Shared by the target (`low_end_deficit_db`) and the judged band (`judged_band_hz`) so
    both find the knee in the same place. The reference and the deficit are read with mains-hum
    notches filled (`fill_hum_notches`), so no strategy is asked to lift a repair back; the
    spectrum returned is the raw one, for `passband_ripple_db`. `None` when the mix has no
    usable plateau.
    """
    freqs, response = mean_spectrum(material.mono_mix, material.fs)
    filled = fill_hum_notches(freqs, response, *params.diagnose.band_hz)
    level, plateau_hz = plateau_reference(
        filled, freqs, params.diagnose, params.exclude_bands_hz
    )
    if not math.isfinite(level):
        return None
    deficit = smooth_unexcluded(
        np.maximum(-(filled - level), 0.0), freqs, params.exclude_bands_hz, 15
    )
    on_grid = np.interp(DESIGN_GRID, freqs, deficit, left=deficit[0], right=0.0)
    anchor = _deficit_anchor(DESIGN_GRID, on_grid, params, plateau_hz)
    return freqs, response, level, plateau_hz, on_grid, anchor


def _judged_top_hz(
    anchor_hz: float,
    params: "PipelineParams",
    noise_floor_hz: float = math.nan,
    *,
    ceiling: bool = True,
) -> float:
    """Upper edge of the judged band — and the pivot of the goal below the knee.

    The deficit's first settled end (where the correction stops), no higher than the bass
    ceiling (`AcceptParams.bass_ceiling_hz`) unless `ceiling` is false, but at least
    `min_judge_octaves` above the band's floor, so there is always enough band to read a
    slope over.
    """
    low = params.verify_floor_hz
    if not math.isnan(noise_floor_hz):
        low = max(low, noise_floor_hz)
    widest = low * 2.0**params.accept.min_judge_octaves
    if ceiling and params.accept.bass_ceiling_hz is not None:
        anchor_hz = min(anchor_hz, params.accept.bass_ceiling_hz)
    return min(max(anchor_hz, widest), float(DESIGN_GRID[-1]))


def low_end_deficit_db(
    material: Material,
    params: "PipelineParams",
    noise_floor_hz: float = math.nan,
    *,
    measured=None,
) -> np.ndarray | None:
    """What the mix's low end is missing: the most any strategy may ask a filter to restore.

    Measured against the **goal** below the knee: `verify.house_curve_db` at
    `AcceptParams.target_tilt_db_per_octave`, pivoting at the top of the judged band. Flat by
    default; a positive tilt asks for a rising low end, a negative one for a gentle rolloff.
    The deficit is kept from the bottom up to its first settled end (`_deficit_anchor`) and
    tapered off above it.

    A shortfall *above* that point is not a missing low end. It is the passband's own shape —
    a bass-heavy source whose plateau sits at the bottom of the band reads everything above
    it as "deficit" — and a strategy allowed to fill it reshapes the passband. It did: a
    +18.7 dB parametric boost at 88 Hz on a never-filtered corpus title (E2).

    This is `flatten`'s unpriced target; every strategy's target is capped by it in
    `priced_by_evidence`. `None` when the mix has no usable plateau. `measured` is
    `_flat_deficit(material, params)` when the caller already has it.
    """
    if measured is None:
        measured = _flat_deficit(material, params)
    if measured is None:
        return None
    freqs, response, level, plateau_hz, on_grid, anchor = measured
    tilt = params.accept.target_tilt_db_per_octave
    if tilt != 0.0:
        goal = house_curve_db(
            freqs, _judged_top_hz(anchor, params, noise_floor_hz), tilt
        )
        filled = fill_hum_notches(freqs, response, *params.diagnose.band_hz)
        deficit = smooth_unexcluded(
            np.maximum(level + goal - filled, 0.0),
            freqs,
            params.exclude_bands_hz,
            15,
        )
        on_grid = np.interp(DESIGN_GRID, freqs, deficit, left=deficit[0], right=0.0)
        anchor = _deficit_anchor(DESIGN_GRID, on_grid, params, plateau_hz)
    return on_grid * _taper(DESIGN_GRID, anchor, params.flatten_taper_ratio)


MAINS_HZ = (50.0, 60.0)
# a hum-removal notch is 2-3.4 Hz wide at -6 dB (Glory, measured); the surround stays well
# inside the 50 Hz spacing so it never reaches the next harmonic
HUM_NOTCH_HALF_WIDTH_HZ = 2.5
HUM_SURROUND_HALF_WIDTH_HZ = 10.0
# the mix's texture is measured about a cubic in log frequency, so an LFE-led mix's knee above
# the crossover is trend, not ripple (plans/texture-yardstick-sub-band.md)
MIX_TEXTURE_TREND_DEGREE = 3


def mains_hum_notches(
    freqs: np.ndarray, response: np.ndarray, low: float, high: float
) -> tuple[tuple[float, float], ...]:
    """The bands of a hum-removal comb in `low`-`high`, or none.

    A harmonic is notched when the spectrum's minimum within `HUM_NOTCH_HALF_WIDTH_HZ` of it
    lies below the lowest point of its surround by more than the surround's own crest-to-trough
    spread — deeper than anything the programme does nearby, measured against the programme
    beside it, no dB constant. A comb is every harmonic of one mains frequency in the band
    notched, and at least two of them: one deep dip at a round frequency is not a repair.

    On the 28 real titles and 63 corpus cases at hand only Glory qualifies (1.48-2.21 at 60, 120
    and 180 Hz); nothing else exceeds 0.61 at any harmonic but A Star Is Born's 60 Hz (1.28),
    whose other harmonics do not.
    """
    for mains in MAINS_HZ:
        centres = [c for c in np.arange(mains, high + 1e-9, mains) if c >= low]
        if len(centres) < 2:
            continue
        notched = []
        for centre in centres:
            offset = np.abs(freqs - centre)
            inner = offset <= HUM_NOTCH_HALF_WIDTH_HZ
            surround = (offset <= HUM_SURROUND_HALF_WIDTH_HZ) & ~inner
            if not inner.any() or not surround.any():
                break
            beside = response[surround]
            if np.min(beside) - np.min(response[inner]) <= np.ptp(beside):
                break
            notched.append(
                (
                    float(centre - HUM_NOTCH_HALF_WIDTH_HZ),
                    float(centre + HUM_NOTCH_HALF_WIDTH_HZ),
                )
            )
        else:
            return tuple(notched)
    return ()


def hum_notches(
    freqs: np.ndarray, response: np.ndarray, low: float, high: float
) -> tuple[tuple[float, float], ...]:
    """Each mains harmonic in `low`-`high` notched on its own, as a band; a comb not required.

    A harmonic is notched when the spectrum's minimum within `HUM_NOTCH_HALF_WIDTH_HZ` of it
    lies further below its surround's log-frequency trend than the surround swings about that
    trend: the `mains_hum_notches` test, about a line rather than the surround's raw floor.
    The raw floor measures the slope too, and hum is often removed where the passband is
    falling away: Bonnie and Clyde's 16 dB notch at 120 Hz and White Heat's 15 dB one at
    100 Hz scored 0.57 and 0.61 against it and were missed, and the designs placed narrow
    peaks of +12.5 and +11 dB in them (TODO 29, F11).

    One harmonic suffices here, where `mains_hum_notches` demands the whole comb, because
    what is done with the answer is different: `fill_hum_notches` replaces a notch with its
    surround's trend, so a dip wrongly called a notch is changed by no more than its own
    depth. Measured on 20 real titles at 50/60 Hz harmonics to 250 Hz: every notch
    beqdesigner's library review listed qualifies (1.26-2.91), nothing on the 11 baseline
    titles does (at most 0.80), and Butch Cassidy's 2 dB dips at 180 and 240 Hz do (1.26, 1.00)
    — filled, they move the spectrum by 2 dB.
    """
    notched: list[tuple[float, float]] = []
    for mains in MAINS_HZ:
        for centre in np.arange(mains, high + 1e-9, mains):
            if centre < low:
                continue
            offset = np.abs(freqs - centre)
            inner = offset <= HUM_NOTCH_HALF_WIDTH_HZ
            surround = (offset <= HUM_SURROUND_HALF_WIDTH_HZ) & ~inner
            if not inner.any() or surround.sum() < 3:
                continue
            octaves = np.log2(freqs[surround])
            trend = np.polyfit(octaves, response[surround], 1)
            about = response[surround] - np.polyval(trend, octaves)
            deepest = np.flatnonzero(inner)[np.argmin(response[inner])]
            depth = np.polyval(trend, np.log2(freqs[deepest])) - response[deepest]
            if depth > np.ptp(about):
                band = (
                    float(centre - HUM_NOTCH_HALF_WIDTH_HZ),
                    float(centre + HUM_NOTCH_HALF_WIDTH_HZ),
                )
                if band not in notched:
                    notched.append(band)
    return tuple(sorted(notched))


def fill_hum_notches(
    freqs: np.ndarray, response: np.ndarray, low: float, high: float
) -> np.ndarray:
    """`response` with each `hum_notches` band replaced by its surround's log-frequency trend.

    A notch at mains frequency is noise removed on purpose, not a rolloff: read as a deficit,
    the target asks to lift it back and the fitter spends a narrow peak restoring the hum with
    whatever programme was left in it. Filled, the target asks there for what it asks beside
    it, and the notch stays in the material below the corrected level. Filled rather than
    excluded (`--exclude`), because an exclusion asks for zero correction — a dip the fitter
    would then have to dig inside a boost — and one inside the judged band withholds the run.
    """
    filled = np.array(response, dtype=np.float64, copy=True)
    for band_low, band_high in hum_notches(freqs, response, low, high):
        centre = (band_low + band_high) / 2.0
        offset = np.abs(freqs - centre)
        inner = offset <= HUM_NOTCH_HALF_WIDTH_HZ
        surround = (offset <= HUM_SURROUND_HALF_WIDTH_HZ) & ~inner
        trend = np.polyfit(np.log2(freqs[surround]), response[surround], 1)
        filled[inner] = np.maximum(
            response[inner], np.polyval(trend, np.log2(freqs[inner]))
        )
    return filled


def passband_ripple_db(
    material: Material,
    params: "PipelineParams",
    noise_floor_hz: float = math.nan,
    *,
    trend_degree: int = 1,
    measured=None,
) -> tuple[float, tuple[float, float]] | None:
    """The programme's own texture where nothing is missing: crest-to-trough, dB, and where.

    Measured on the same smoothed mean spectrum the deficit is, over the passband above the
    correction — the top of the judged band to the top of the analysis band — as the spread of
    the curve about its own log-frequency trend, so a tilted passband is not read as ripple.

    The trend is a polynomial of `trend_degree` in log frequency. The mix's texture blocker
    asks for a cubic (`MIX_TEXTURE_TREND_DEGREE`). In an LFE-led mix the level falls away
    where the LFE channel's content ends (60-100 Hz), a knee a straight line cannot remove, so
    it read as ripple and withheld a real deficit: 9 (2009) measured 8.8 dB of "ripple" against
    a 6.2 dB shortfall, 2.2 dB about a cubic. The band is not shortened instead. Crest to
    trough shrinks with the number of bins even on noise, so ending it at the crossover lowered
    every yardstick and admitted a broadband negative on the corpus. A cubic keeps the band the
    1x boundary was calibrated on and leaves the negatives where they were: at most 0.76x about
    a cubic against 0.77x about a line, with every real and filtered title at 1.08x and up.
    Each channel's own rule (`channels_missing_low_end`) keeps the line.

    Crest to trough, not a one-sided dip, because the reference sits near the 90th percentile
    of the spectrum, on the crests: a shortfall measured from it spans the whole swing. On the
    negative corpus (E2) every unfiltered title's low-end deficit came in
    under this (at most 0.77x); every real title and injected filter above it (1.08x and up).
    Mains-hum notches (`mains_hum_notches`) are left out of it: a comb cut at every harmonic of
    50 or 60 Hz is a repair, not texture, and on Glory its 12-13 dB troughs read as 15.4 dB of
    ripple on a passband that otherwise swings 7.

    `None` when there is no passband left above the correction to measure. `measured` is
    `_flat_deficit(material, params)` when the caller already has it.
    """
    if measured is None:
        measured = _flat_deficit(material, params)
    if measured is None:
        return None
    freqs, response, _, _, _, anchor = measured
    # the passband above the deficit's own end, wherever the bass ceiling stops the correction
    low, high = (
        _judged_top_hz(anchor, params, noise_floor_hz, ceiling=False),
        params.diagnose.band_hz[1],
    )
    bands = (*params.exclude_bands_hz, *mains_hum_notches(freqs, response, low, high))
    band = (freqs >= low) & (freqs <= high) & unexcluded(freqs, bands)
    if band.sum() < 8:
        return None
    smooth = smooth_unexcluded(response, freqs, bands, 15, levels=True)[band]
    octaves = np.log2(freqs[band])
    about = smooth - np.polyval(np.polyfit(octaves, smooth, trend_degree), octaves)
    return float(np.max(about) - np.min(about)), (low, high)


def channels_missing_low_end(material: Material, params: "PipelineParams") -> list[str]:
    """The channels whose own low end falls short by more than their own texture.

    Each channel on its own: its deficit against its own plateau (`low_end_deficit_db`, toward
    flat) against the crest-to-trough ripple of its own passband (`passband_ripple_db`) — the
    texture rule applied per channel, the same 1x boundary and no constant. This replaced a
    fixed 14 dB/octave steepest-slope threshold (T3). On the corpus the slope
    decided on noise — unfiltered channels measured 8.5-22.9 dB/octave, injected 2nd-order
    filters 13.5-23.3 — while this separated them completely: filtered channels 4.6-19.1x,
    unfiltered 0.15-0.82x. A channel whose deficit or ripple cannot be measured is not restored.
    """
    flat = dataclasses.replace(
        params, accept=dataclasses.replace(params.accept, target_tilt_db_per_octave=0.0)
    )
    names = []
    for name, samples in material.channels.items():
        solo = Material(name, material.fs, samples, {}, material.coverage)
        # both rules read the same measurement: one Welch pass a channel, not two
        measured = _flat_deficit(solo, flat)
        if measured is None:
            continue
        deficit = low_end_deficit_db(solo, flat, measured=measured)
        texture = passband_ripple_db(solo, flat, measured=measured)
        if deficit is not None and texture is not None and deficit.max() > texture[0]:
            names.append(name)
    return names


def _worth_correcting(target: np.ndarray, params: "PipelineParams") -> bool:
    """Whether an evidence-priced target asks for more than the goal tolerance anywhere."""
    return float(np.max(target)) > params.accept.goal_tolerance_db


def _held_below_floor(
    target: np.ndarray, floor_hz: float
) -> tuple[np.ndarray, list[str]]:
    """Hold a target flat below the tracking floor, never above its own value there.

    Below the floor nothing tracks the passband, so there is nothing to recover: the boost is
    held at its value at the floor rather than chasing a curve that describes noise. Temporal
    contrast alone licenses up to 14 dB more down there on real titles (E5),
    so this is the only place the tracking evidence reaches a target.
    """
    notes: list[str] = []
    if math.isnan(floor_hz):
        return target, notes
    below = DESIGN_GRID < floor_hz
    if not below.any():
        return target, notes
    held = float(np.interp(floor_hz, DESIGN_GRID, target))
    withheld = float(np.max(target[below])) - held
    # The hold cannot exceed the local measured deficit.
    over_by = float(np.max(held - target[below]))
    target = np.where(below, np.minimum(held, target), target)
    if withheld >= 0.5:
        notes.append(
            f"noise floor binds: the target asks for a further {withheld:.1f} dB below "
            f"{floor_hz:.1f} Hz, held flat because nothing down there tracks the passband"
        )
    if over_by >= 0.5:
        notes.append(
            f"noise-floor hold capped at the local target below {floor_hz:.1f} Hz: "
            f"the flat hold at {held:.1f} dB would have exceeded it by up to "
            f"{over_by:.1f} dB"
        )
    return target, notes


def priced_by_evidence(
    target: np.ndarray,
    envelopes,
    diagnosis: Diagnosis,
    params: "PipelineParams",
    deficit_db: np.ndarray | None = None,
) -> tuple[np.ndarray, list[str]]:
    """Bound a target by every piece of evidence, the same way for every strategy.

    In order: held flat below the tracking floor (`_held_below_floor`); capped at the mix's
    measured low-end deficit, when `deficit_db` is given (`low_end_deficit_db`); clipped to peak–quiet
    contrast minus its uncertainty, where missing or excluded bins license zero boost. The
    result is the target passed to fitting.

    Only `flatten` used to get the first two. A model inversion or a channel restoration
    handed straight to the ceiling asked for 10 dB more than `flatten` below the floor of 28
    Years Later, and a parametric target reached 1.54 times the measured deficit on Send Help
    — the ambition E3 found selection rewarding.
    """
    target, notes = _held_below_floor(target, diagnosis.noise_floor_hz)
    ceiling_hz = params.accept.bass_ceiling_hz
    if ceiling_hz is not None:
        # tapered to nothing at the bass ceiling, over the same ratio a deficit closes over
        capped = target * _taper(
            DESIGN_GRID,
            ceiling_hz / params.flatten_taper_ratio,
            params.flatten_taper_ratio,
        )
        cut = int(np.argmax(target - capped))
        if target[cut] - capped[cut] > 0.5:
            notes.append(
                f"bass ceiling binds: the target asks for {target[cut]:.1f} dB at "
                f"{DESIGN_GRID[cut]:.1f} Hz, tapered to nothing by {ceiling_hz:g} Hz"
            )
        target = capped
    if deficit_db is not None:
        excess = target - deficit_db
        worst = int(np.argmax(excess))
        if excess[worst] > 0.5:
            notes.append(
                f"deficit cap binds: the target asks for {target[worst]:.1f} dB at "
                f"{DESIGN_GRID[worst]:.1f} Hz, where the mix is {deficit_db[worst]:.1f} dB "
                "below its reference"
            )
        target = np.minimum(target, deficit_db)
    ceiling = contrast_ceiling_db(envelopes, params)
    if (
        params.max_target_boost_db is not None
    ):  # a request's own cap (contract 1.5 `max_boost`)
        if float(np.max(target)) > params.max_target_boost_db + 0.5:
            notes.append(
                f"the requested cap binds: the target is held to {params.max_target_boost_db:g} dB"
            )
        ceiling = np.minimum(ceiling, params.max_target_boost_db)
    # which bins failed or lacked evidence is a property of the run, not of this target, and
    # `analyse` already reports it once in the run's limitations
    clipped = target - ceiling
    worst_bin = int(np.argmax(clipped))
    if clipped[worst_bin] > 0.5:
        notes.append(
            f"boost cap binds: the target claims {target[worst_bin]:.1f} dB at "
            f"{DESIGN_GRID[worst_bin]:.1f} Hz; the measured margin supports "
            f"{ceiling[worst_bin]:.1f} dB there at {params.confidence_z:.2g} standard "
            "errors of confidence"
        )
    return np.clip(target, 0.0, ceiling), notes


def flatten_targets(
    material: Material,
    diagnosis: Diagnosis,
    envelopes,
    identification: "Identification | None",
    params: "PipelineParams",
    *,
    measured=None,
) -> list[Proposal]:
    """Request enough boost to reach the mix's own spectral plateau.

    The plateau-relative deficit, tapered where it closes, then priced — held below the
    tracking floor and clipped to measured contrast — like every other strategy's target.
    `measured` is `_flat_deficit(material, params)` when the caller already has it.
    """
    unpriced = low_end_deficit_db(
        material, params, diagnosis.noise_floor_hz, measured=measured
    )
    if unpriced is None:
        return []
    target, notes = priced_by_evidence(unpriced, envelopes, diagnosis, params, unpriced)
    if not _worth_correcting(target, params):
        return []
    return [
        Proposal(
            "flatten", target_db=target, unpriced_target_db=unpriced, notes=tuple(notes)
        )
    ]


def counterfactual_targets(
    material: Material,
    diagnosis: Diagnosis,
    envelopes,
    identification: "Identification | None",
    params: "PipelineParams",
    *,
    measured=None,
) -> list[Proposal]:
    """Build priced mix targets from individually restored channels.

    Try each restoration cap, re-sum the channels, price the resulting mix
    deficit by contrast, and deduplicate targets before fitting. `measured` is
    `_flat_deficit(material, params)` when the caller already has it.
    """
    names = channels_missing_low_end(material, params)
    if not names:
        return []
    # Reuse channel spectra across restoration caps.
    restoration = _Restoration(
        material,
        diagnosis,
        params.playback,
        names,
        mix_db=None if measured is None else measured[1],
    )
    deficit = low_end_deficit_db(
        material, params, diagnosis.noise_floor_hz, measured=measured
    )
    proposals: list[Proposal] = []
    # A cap reaches the restoration only through each channel's boost curve, so a cap whose
    # curves equal an earlier cap's restores the same mix: a cap that binds nowhere (45 and
    # 50 dB beside 35 on Caught Stealing; every cap past 25 on Black Bag). Comparing the
    # curves costs nothing; the restoration they spare is a transform of the whole mix.
    restored: list[tuple[dict[str, np.ndarray], np.ndarray]] = []
    for cap in params.restore_caps_db:
        boosts = _restoration_boosts(diagnosis, cap, params, restoration)
        for earlier, earlier_target in restored:
            if earlier.keys() == boosts.keys() and all(
                np.array_equal(earlier[name], boost) for name, boost in boosts.items()
            ):
                unpriced = earlier_target
                break
        else:
            unpriced = _restored_target(
                material, diagnosis.freqs, boosts, params, restoration
            )
            restored.append((boosts, unpriced))
        target, capped = priced_by_evidence(
            unpriced, envelopes, diagnosis, params, deficit
        )
        if not _worth_correcting(target, params):
            logger.info(
                f"  cap {cap:.0f} dB: within {params.accept.goal_tolerance_db:g} dB of the "
                "goal, nothing to correct"
            )
            continue
        # Skip caps that produce the same priced target.
        for seen in proposals:
            if np.allclose(seen.target_db, target, atol=1e-6):
                logger.info(
                    f"  cap {cap:.0f} dB: target identical to {seen.label}; not refitting"
                )
                break
        else:
            proposals.append(
                Proposal(
                    f"counterfactual/{cap:.0f}dB",
                    target_db=target,
                    unpriced_target_db=unpriced,
                    notes=tuple(capped),
                )
            )
    return proposals


def parametric_params(params: PipelineParams) -> DesignParams:
    """The effective configuration used by both parametric derivation and its cache key."""
    return DesignParams(
        max_boost_db=params.parametric_max_boost_db,
        max_drift_db=params.accept.max_drift_db,
        max_gain_db=params.max_gain_db,
        max_sections=params.max_sections,
        residual_target_db=params.residual_target_db,
        residual_band_hz=params.residual_band_hz,
        confidence_z=params.confidence_z,
        lowest_frequency_hz=params.lowest_frequency_hz,
        realisation=params.realisation,
        fit_seeds=params.fit_seeds,
    )


@dataclass(frozen=True, slots=True)
class ParametricDerivation:
    """Everything a parametric proposal is derived from beyond the analysis: its cache key.

    `parametric_params` is only what `design` fits with. `parametric_targets` also measures the
    mix's deficit against the goal, prices the target through `priced_by_evidence` and drops it
    inside the goal tolerance, and those read the goal dials, the deficit-anchor and taper
    rules and the verification floor off `PipelineParams`. Keyed on the fitter's settings
    alone, a rerun with a different `--goal-tilt` reused the old goal's proposal
    (C3). Exclusions and the plateau rule reach the key through
    `DiagnoseParams`, which the key already holds.
    """

    design: DesignParams
    target_tilt_db_per_octave: float
    goal_tolerance_db: float
    min_judge_octaves: float
    verify_floor_hz: float
    flatten_settled_octaves: float
    flatten_deficit_floor_db: float
    flatten_taper_ratio: float
    exclude_bands_hz: tuple[tuple[float, float], ...]


def parametric_derivation(params: PipelineParams) -> ParametricDerivation:
    """The configuration component of the parametric stage's cache key."""
    return ParametricDerivation(
        design=parametric_params(params),
        target_tilt_db_per_octave=params.accept.target_tilt_db_per_octave,
        goal_tolerance_db=params.accept.goal_tolerance_db,
        min_judge_octaves=params.accept.min_judge_octaves,
        verify_floor_hz=params.verify_floor_hz,
        flatten_settled_octaves=params.flatten_settled_octaves,
        flatten_deficit_floor_db=params.flatten_deficit_floor_db,
        flatten_taper_ratio=params.flatten_taper_ratio,
        exclude_bands_hz=params.exclude_bands_hz,
    )


def parametric_targets(
    material: Material,
    diagnosis: Diagnosis,
    envelopes,
    identification: "Identification | None",
    params: "PipelineParams",
    *,
    measured=None,
) -> list[Proposal]:
    """Propose the identified rolloff's protected and evidence-priced inverse.

    `measured` is `_flat_deficit(material, params)` when the caller already has it.
    """
    if identification is None or not identification.detected:
        return []
    deficit = low_end_deficit_db(
        material, params, diagnosis.noise_floor_hz, measured=measured
    )
    result = design(
        identification,
        envelopes,
        parametric_params(params),
        price_target=lambda target: priced_by_evidence(
            target, envelopes, diagnosis, params, deficit
        ),
    )
    if not result.filters:
        logger.info(f"  parametric declined: {result.decline_reason}")
        return []
    if result.target_db is not None and not _worth_correcting(result.target_db, params):
        logger.info("  parametric: within the goal tolerance, nothing to correct")
        return []
    return [
        Proposal(
            "parametric",
            filters=result.filters,
            residual_db=result.residual_db,
            target_db=result.target_db,
            unpriced_target_db=result.unpriced_target_db,
            method=result.method,
            notes=result.target_notes,
            effective_params=repr(parametric_params(params)),
        )
    ]


@dataclass(frozen=True, slots=True)
class Strategy:
    """One way of deriving a target, and what deriving it costs to repeat.

    `cache_modules` is what a strategy declares when its *derivation* is expensive enough to be
    worth keeping — the module set its output depends on, so the cache knows when to drop it.
    `None` means derive it every time, which is right for a strategy that is a few hundred
    milliseconds of deterministic numpy.
    """

    derive: "Callable[..., list[Proposal]]"
    cache_modules: tuple[str, ...] | None = None
    effective_params: Callable[[PipelineParams], object] = lambda params: params
    """Settings the derivation reports it ran with, recorded on each proposal."""
    cache_params: Callable[[PipelineParams], object] | None = None
    """Everything derivation reads, as the configuration component of its cache key.

    `None` means `effective_params`. A strategy whose reported settings are narrower than what
    it reads must declare this, or a changed setting is served a stale proposal."""

    def cache_config(self, params: PipelineParams) -> object:
        return (self.cache_params or self.effective_params)(params)


STRATEGIES = {
    "flatten": Strategy(flatten_targets),
    "counterfactual": Strategy(counterfactual_targets),
    "parametric": Strategy(
        parametric_targets,
        cache.PARAMETRIC_MODULES,
        parametric_params,
        parametric_derivation,
    ),
}
"""Every way of deriving a target, by name. All equal citizens of the same pipeline.

`parametric` is the one that caches, because it is the one whose target derivation runs an
optimiser: it calls `design`, which calls the fitter, and that is more than any other single
stage of a run. What it contributes is a statement about
the *material* — does this look like a deliberate rolloff, of what alignment and order — which
does not change between runs of the same code over the same title. `flatten` and
`counterfactual` derive a curve directly and are not worth the round trip.
"""


def cached_module_sets() -> list[tuple[str, ...]]:
    """Every module set a stage-cache key digests: the analysis and each caching strategy's.

    One list for the key and for the frozen build's baked digests (`beqforge.spec`), so the
    two cannot drift apart.
    """
    sets = [cache.ANALYSIS_MODULES]
    for strategy in STRATEGIES.values():
        if strategy.cache_modules is not None and strategy.cache_modules not in sets:
            sets.append(strategy.cache_modules)
    return sets


def _usable(store: "cache.Store | None") -> "cache.Store | None":
    """The store, or None when this build cannot key a stage (`cache.CacheUnavailable`)."""
    if store is None:
        return None
    try:
        for modules in cached_module_sets():
            cache.digest_of(modules)
    except cache.CacheUnavailable as unavailable:
        logger.warning(f"Running without the stage cache: {unavailable}")
        return None
    return store


@dataclass(frozen=True, slots=True)
class _Restoration:
    """What restoring a channel needs that does not depend on how far it is restored.

    The spectrum of each filtered channel, the bin axis, and the mix's own reference curve.
    A cap changes only the ceiling applied to the boost, so recomputing these per cap was a
    forward transform of a two-hour signal a channel for one answer.
    """

    names: list[str]
    """The channels to restore — `channels_missing_low_end` in a run."""
    spectra: dict[str, np.ndarray]
    bins: np.ndarray
    before_db: np.ndarray
    mix: np.ndarray
    """The mix a restored channel is re-summed into — see `_restoration_mix`."""
    gains: dict[str, float]
    """Each channel's weight in `mix`."""
    length: int
    """Transform length: the programme zero-padded to a length the FFT factors quickly.

    Unpadded, the length is whatever the programme happens to be, and a two-hour title can
    factor as 2*3*613*1741 or 7*7*144779 — pocketfft's slow path, measured at 1.9 s a transform
    and 86 s for one title's counterfactual targets. Padding (typically by under 1%) takes that
    to about 0.1 s. It changes the restoration only at the programme's ends, where the
    zero-phase gain's circular wrap now reads zeros instead of the other end of the film."""

    def __init__(
        self,
        material: Material,
        diagnosis: Diagnosis,
        playback: PlaybackParams | None = None,
        names: list[str] | None = None,
        mix_db: np.ndarray | None = None,
    ) -> None:
        """`mix_db` is `mean_spectrum(material.mono_mix, material.fs)[1]`, when the caller
        already has it; a mix rebuilt at other gains is measured here."""
        names = diagnosis.filtered_channels if names is None else names
        object.__setattr__(self, "names", list(names))
        mix, gains = _restoration_mix(material, playback or PlaybackParams())
        object.__setattr__(self, "mix", mix)
        object.__setattr__(self, "gains", gains)
        length = scipy.fft.next_fast_len(len(mix), real=True)
        spectra = {name: np.fft.rfft(material.channels[name], length) for name in names}
        object.__setattr__(self, "spectra", spectra)
        object.__setattr__(self, "length", length)
        object.__setattr__(
            self,
            "bins",
            np.fft.rfftfreq(length, 1.0 / material.fs),
        )
        if mix_db is None or mix is not material.mono_mix:
            mix_db = mean_spectrum(mix, material.fs)[1]
        object.__setattr__(self, "before_db", mix_db)


def _restoration_mix(
    material: Material, playback: PlaybackParams
) -> tuple[np.ndarray, dict[str, float]]:
    """The mix a counterfactual restoration is re-summed into, and each channel's weight in it.

    `material.mono_mix` carries §2's fixed weights. The deficit a restoration reads is a
    question about the sub feed the playback model describes, so when that model weights the
    LFE against the mains differently, the mix is rebuilt from the channels at the model's
    gains. Only the ratio matters — the deficit is read against the mix's own plateau, so a
    common gain cancels — and at §2's ratio the stored mix is used exactly as it stands.
    """
    stored_ratio_db = 20.0 * math.log10(LFE_GAIN / MAIN_GAIN)
    if math.isclose(
        playback.lfe_gain_db - playback.main_gain_db, stored_ratio_db, abs_tol=1e-9
    ):
        return material.mono_mix, {
            name: LFE_GAIN if name == "LFE" else MAIN_GAIN for name in material.channels
        }
    gains = {
        name: 10.0
        ** ((playback.lfe_gain_db if name == "LFE" else playback.main_gain_db) / 20.0)
        for name in material.channels
    }
    mix = np.zeros_like(material.mono_mix, dtype=np.float64)
    for name, samples in material.channels.items():
        mix += gains[name] * samples
    return mix, gains


def counterfactual_target(
    material: Material,
    diagnosis: Diagnosis,
    restore_cap_db: float,
    params: PipelineParams,
    restoration: "_Restoration | None" = None,
) -> np.ndarray:
    """Mix deficit if the filtered channels had never been filtered.

    The inversion is applied to the channel in isolation and the mix rebuilt, so the answer
    accounts for the other channels continuing to supply whatever they supply. That matters:
    a channel 23 dB under the mains contributes nothing to the sum until it is restored, and
    a target computed on the channel alone would not know that.
    """
    restoration = restoration or _Restoration(material, diagnosis, params.playback)
    return _restored_target(
        material,
        diagnosis.freqs,
        _restoration_boosts(diagnosis, restore_cap_db, params, restoration),
        params,
        restoration,
    )


def _restoration_boosts(
    diagnosis: Diagnosis,
    restore_cap_db: float,
    params: PipelineParams,
    restoration: _Restoration,
) -> dict[str, np.ndarray]:
    """Each restored channel's boost at `restore_cap_db`, on `diagnosis.freqs`.

    The only part of a restoration the cap reaches. A channel with nothing to restore is
    left out, as `_restored_target` would skip it.
    """
    freqs = diagnosis.freqs
    boosts: dict[str, np.ndarray] = {}
    for name in restoration.names:
        response = diagnosis.channels[name].response_db
        boost = np.where(
            unexcluded(freqs, params.exclude_bands_hz) & np.isfinite(response),
            np.clip(-np.minimum(response, 0.0), 0.0, restore_cap_db),
            0.0,
        )
        # A quiet channel must earn its own lift before its increased contribution enters
        # the coherent sum. A clean neighbour never lends its allowance to this channel.
        boost = np.minimum(
            boost,
            diagnosis.channels[name].boost_allowance(
                params.confidence_z, params.diagnose.tracking_floor
            ),
        )
        if not np.any(boost > 0):
            continue
        # restoration stops at this channel's own plateau, since that is what its response
        # was referenced to — a common cutoff would restore one channel into its passband
        # while stopping another short of its knee
        knee = freqs > diagnosis.channels[name].plateau_hz[0]
        boosts[name] = np.where(knee, 0.0, boost)
    return boosts


def _restored_target(
    material: Material,
    freqs: np.ndarray,
    boosts: dict[str, np.ndarray],
    params: PipelineParams,
    restoration: _Restoration,
) -> np.ndarray:
    """The mix deficit once each channel in `boosts` (on `freqs`) is lifted and re-summed."""
    # What the lifts add to the mix, summed as spectra: the transform is linear, so one
    # inverse serves every channel rather than one each.
    change = np.zeros(len(restoration.bins), dtype=complex)
    for name, boost in boosts.items():
        boosted = np.flatnonzero(boost)
        if not boosted.size:
            continue
        # nothing is added above the grid point the boost has closed by, a fraction of the axis
        closed = freqs[min(int(boosted[-1]) + 1, len(freqs) - 1)]
        bins = restoration.bins[: np.searchsorted(restoration.bins, closed, "right")]
        gain = np.interp(bins, freqs, boost, left=boost[0], right=0.0)
        gain[~unexcluded(bins, params.exclude_bands_hz)] = 0.0
        change[: len(bins)] += (
            restoration.gains[name]
            * (10.0 ** (gain / 20.0) - 1.0)
            * restoration.spectra[name][: len(bins)]
        )
    mix = restoration.mix
    restored = mix + np.fft.irfft(change, n=restoration.length)[: len(mix)]

    before = restoration.before_db
    grid, deficit = supported_mix_change(
        mix, restored, material.fs, params.confidence_z
    )
    deficit[~unexcluded(grid, params.exclude_bands_hz)] = 0.0
    target = np.interp(DESIGN_GRID, grid, deficit, left=deficit[0], right=0.0)
    target = smooth_unexcluded(target, DESIGN_GRID, params.exclude_bands_hz, 9)
    _, plateau_hz = plateau_reference(
        before, grid, params.diagnose, params.exclude_bands_hz
    )
    anchor = _deficit_anchor(DESIGN_GRID, target, params, plateau_hz)
    target *= _taper(DESIGN_GRID, anchor, params.flatten_taper_ratio)
    target[~unexcluded(DESIGN_GRID, params.exclude_bands_hz)] = 0.0
    return target


def _placements(
    proposals: list[Proposal], params: PipelineParams
) -> list[tuple[float, float]]:
    """Each target's placement span, from its active correction."""
    return [
        correction_band_hz(p.target_db, DESIGN_GRID, params.lowest_frequency_hz)
        for p in proposals
    ]


def _fit_band_hz(
    placements: list[tuple[float, float]], params: PipelineParams
) -> tuple[float, float]:
    """The band `_fit_all` scores every fit on: `residual_band_hz`, widened to cover every
    frequency at which a section can be placed. Shared, so it is also the band each fitted
    candidate's `TargetFit` is measured over."""
    return (
        params.residual_band_hz[0],
        max(params.residual_band_hz[1], *(high for _, high in placements)),
    )


def overlift_allowance(
    material: Material,
    params: PipelineParams,
    judged_band: tuple[float, float],
    *,
    sub_samples: np.ndarray | None = None,
    unfiltered: Unfiltered | None = None,
) -> Ceiling | None:
    """The most a cascade may lift each bin the judge's over-lift bar guards, before fitting.

    `accept.overlift_bar_db` on the unfiltered sub feed, less the material there: the bar
    depends on the material and the judged band, never on a filter, so it can be handed to the
    fitter as a one-sided bound and the fit and the verdict guard the same region the same way.
    `None` when there is no sub feed to measure (the judge cannot run either). `sub_samples`
    is that feed and `unfiltered` its `measure_unfiltered`, when the caller already has them
    (`run` builds both once).
    """
    sub = (
        sub_samples
        if sub_samples is not None
        else bass_managed_sum(material, playback=params.playback)
    )
    if sub is None or not np.any(sub):
        return None
    unfiltered = verify(
        [],
        sub,
        float(material.fs),
        band_hz=judged_band,
        diagnose_params=params.diagnose,
        exclude_bands_hz=params.exclude_bands_hz,
        accept_params=params.accept,
        realisation=params.realisation,
        reference_samples=material.mono_mix,
        playback_model=params.playback.description(),
        log=False,
        unfiltered=unfiltered,
    )
    guard, bar = overlift_bar_db(unfiltered, params.accept)
    return unfiltered.freqs[guard], bar - unfiltered.before_db[guard]


FitOptions = tuple[tuple[list[BiquadSpec], float], list[tuple[list[BiquadSpec], float]]]
"""The fitter's answer for one target, and every fit about as good, fewest sections first."""


def _fit_all(
    proposals: list[Proposal],
    params: PipelineParams,
    ceiling: Ceiling | None = None,
) -> list[FitOptions]:
    """Fit all proposed targets under a shared section escalation.

    Derive each target's placement span from its active correction, expand the
    scored band to cover those spans, and return the fitted cascades in order, each with the
    fits within `residual_target_db` of it (`_choose_fit`). `ceiling`
    (`overlift_allowance`) bounds every fit's lift from above.
    """
    placements = _placements(proposals, params)
    return fit_near_equal_all(
        [
            FitRequest(p.target_db, placement, p.label, ceiling)
            for p, placement in zip(proposals, placements, strict=True)
        ],
        DESIGN_GRID,
        PUBLISH_FS,
        params.max_sections,
        params.residual_target_db,
        # the fitter's own bar for "good enough": fits closer than it are ones it cannot rank
        near_db=params.residual_target_db,
        band_hz=_fit_band_hz(placements, params),
        max_gain_db=params.max_gain_db,
        realisation=params.realisation,
        seeds=params.fit_seeds,
        max_drift_db=params.accept.max_drift_db,
    )


@dataclass(frozen=True, slots=True)
class Analysed:
    """Everything `run` knows before any strategy proposes a target.

    `params` is the run's effective configuration — exclusions merged into every stage — so a
    caller holding this cannot accidentally judge against a different contract than the one
    the analysis used. `blockers` non-empty means the run abstains without proposing anything.
    """

    params: PipelineParams
    identify_params: IdentifyParams
    diagnosis: Diagnosis
    envelopes: Envelopes
    identification: Identification | None
    limitations: tuple[str, ...]
    blockers: tuple[str, ...]
    mix_reference_db: float = math.nan
    mix_plateau_hz: tuple[float, float] = (math.nan, math.nan)
    judged_band_hz: tuple[float, float] | None = None


def analyse(
    material: Material,
    params: PipelineParams | None = None,
    cache_path: "Path | cache.Store | None" = None,
    fresh: bool = False,
    timings: Timings | None = None,
) -> Analysed:
    """Diagnose, extract and identify (from the stage cache when valid), then list blockers.

    The first half of `run`, separable so a regression probe can read the decisions that
    precede fitting — plateau, floors, judged band, evidence ceiling — without paying for a fit.
    """
    timings = timings or Timings()
    store = _usable(cache.as_store(cache_path))
    params = params or PipelineParams()
    # One effective exclusion contract at every stage, including directly configured omissions.
    bands = tuple(
        sorted(
            {
                *params.exclude_bands_hz,
                *params.diagnose.exclude_bands_hz,
                *params.extraction.exclude_bands_hz,
                *params.identify.exclude_bands_hz,
            }
        )
    )
    unexcluded(DESIGN_GRID, bands)  # validate even when all evidence is unavailable
    params = dataclasses.replace(
        params,
        exclude_bands_hz=bands,
        diagnose=dataclasses.replace(params.diagnose, exclude_bands_hz=bands),
        extraction=dataclasses.replace(params.extraction, exclude_bands_hz=bands),
    )
    unknown = set(params.strategies) - STRATEGIES.keys()
    if unknown:
        raise ValueError(
            f"unknown strategy {sorted(unknown)!r}; have {', '.join(sorted(STRATEGIES))}"
        )
    logger.info("=" * 80)
    logger.info(f"Material: {material}")

    identification: Identification | None = None
    # the run's exclusions are the run's, whichever stage reads the spectrum
    identify_params = dataclasses.replace(
        params.identify,
        exclude_bands_hz=tuple(
            dict.fromkeys((*params.identify.exclude_bands_hz, *params.exclude_bands_hz))
        ),
    )

    analysis_key = (
        None
        if store is None
        else cache.key_for(
            "analysis",
            cache.ANALYSIS_MODULES,
            material,
            params.diagnose,
            params.extraction,
            identify_params,
        )
    )
    stored = None if store is None or fresh else store.load("analysis", analysis_key)

    logger.info("=" * 80)
    logger.info("Per-channel decomposition")
    if stored is not None:
        with timings.stage("analysis/cached"):
            analysis = cache.analysis_from_json(stored)
        diagnosis = analysis.diagnosis
        envelopes = analysis.envelopes
        identification = analysis.identification
        for channel in diagnosis.channels.values():
            logger.info(f"  {channel}")
        logger.info(f"Extracted {envelopes}")
        if identification is not None:
            logger.info(f"Identified {identification}")
    else:
        with timings.stage("diagnose"):
            diagnosis = diagnose(material, params.diagnose, params.extraction)

        with timings.stage("extract"):
            envelopes = extract(
                material.mono_mix, float(material.fs), params.extraction
            )
        with timings.stage("identify"):
            try:
                identification = identify_rolloff(envelopes, identify_params)
            except ValueError as unusable:
                logger.warning(f"Sum-based identification unavailable: {unusable}")
        if store is not None:
            store.store(
                "analysis",
                analysis_key,
                cache.analysis_to_json(
                    cache.Analysis(diagnosis, envelopes, identification)
                ),
            )

    limitations = evidence_notes(envelopes, params.confidence_z)
    limitations.extend(
        (
            "mastering-rolloff support: unavailable from programme alone; spectral shape and level invariance are non-identifying features",
            "correction support is conditional: quiet frames must represent additive stationary noise, loud frames independent programme events, and tracking must not be stopband leakage",
            "preference shaping: reference-to-plateau restoration assumes the desired original spectrum; temporal contrast is not SNR and bootstrap precision does not validate that assumption",
        )
    )
    with timings.stage("dc_offset"):
        limitations.extend(steps.note() for steps in dc_steps(material))
    blockers = []
    mix_freqs, mix_response = mean_spectrum(material.mono_mix, material.fs)
    mix_level, region = plateau_reference(
        mix_response, mix_freqs, params.diagnose, params.exclude_bands_hz
    )
    if not math.isfinite(mix_level):
        blockers.append("no usable contiguous mix plateau; restoration withheld")
    if material.coverage != "complete_programme":
        blockers.append(
            "excerpt: programme quiet-frame evidence unavailable; restoration withheld"
        )
    if not material.channels:
        blockers.append("channel evidence unavailable; restoration withheld")
        blockers.append("playback verification unavailable: no channel decomposition")
    if not envelopes.loud_frames:
        blockers.append("no qualifying loud events; restoration withheld")
    if not np.any(envelopes.boost_ceiling(params.confidence_z) > 0):
        blockers.append("no bins support a positive correction; restoration withheld")
    judged = None
    flat = None
    if math.isfinite(mix_level):
        limitations.append(
            f"mix reference: contiguous plateau {region[0]:.3f}-{region[1]:.3f} Hz, "
            f"median {mix_level:.6f} dB; shared by targets and verification"
        )
        # A BEQ acts on the sub feed. A reference that starts above the band the sub plays is
        # not a bass passband, so a deficit read against it is the shape of whatever carries
        # the mix up there — typically a dialogue-led mix with no authored bass, where the
        # centre carries the plateau and the LFE is empty — not a rolloff to restore.
        # Only when nothing in the sub band tracks the programme, though: a filter can slope
        # a real bass passband away until the only flat region left is above the sub band
        # (Black Bag with LR4 @ 30 injected — plateau 50-83 Hz gone, content tracking to
        # 9 Hz), and that low end is content to restore, not an absence of bass. NaN means
        # every band tracked.
        sub_edge = min(
            corner
            for corner in (params.playback.crossover_hz, params.playback.bus_lowpass_hz)
            if corner is not None
        )
        if region[0] >= sub_edge and diagnosis.noise_floor_hz >= sub_edge:
            blockers.append(
                "no usable contiguous mix plateau in the band the sub plays: the mix's only "
                f"flat region is {region[0]:.1f}-{region[1]:.1f} Hz, above the "
                f"{sub_edge:g} Hz sub-feed low-pass, and "
                + (
                    "nothing below it tracks the programme (tracking stops at "
                    f"{diagnosis.noise_floor_hz:.1f} Hz)"
                    if diagnosis.tracking_measured
                    else "tracking below it could not be measured"
                )
                + ", so there is no bass passband to restore towards; restoration withheld"
            )
        # A reference is what a correction restores towards, so it has to leave a band below
        # it that a correction could be judged over: `min_judge_octaves` above the judging
        # floor. Starting lower, there is no low end beneath it to restore, whether the
        # plateau is a whole flat passband (an unfiltered mix, flat 4-200 Hz) or rumble at the
        # very bottom of the spectrum under a programme that sits far higher (Don't Bother to
        # Knock and Ace in the Hole at 4.0-10.8 Hz, Sunset Boulevard 5.2-13.5, The Favourite
        # 6.5-8.9, Evil Does Not Exist 8.7-13.1; TODO 29, O2), where a shortfall or ripple
        # read against it means nothing. Every other real title at hand starts at 12 Hz or
        # above.
        # The exception is a bass passband whose knee lands just under that line: the plateau
        # reaches another `min_judge_octaves` above it, and the band beneath it falls short by
        # more than the passband's own ripple (A Quiet Place: Day One 9.9-44.2 Hz, 15.9 dB
        # short against 3.4 dB of ripple; Elysium 9.3-54.8, 6.8 against 5.1; Pan 10.0-43.8,
        # 7.0 against 3.1; TODO 31). Every rumble plateau above ends by 15 Hz, and The
        # Traitor (6.5-15.0), We Own the Night (7.3-10.4) and Synecdoche, New York
        # (8.3-11.9) fall short by more than their ripple, so the extent is what separates
        # them; Battle: Los Angeles (7.5-72.1) reaches but is 1.3 dB short of 4.8.
        lowest_reference = params.verify_floor_hz * 2.0**params.accept.min_judge_octaves
        infrasonic = region[0] < lowest_reference
        bottomed = infrasonic and (
            region[1] < lowest_reference * 2.0**params.accept.min_judge_octaves
        )
        # the texture check, the deficit and the judged band all read the mix against its own
        # plateau: one Welch pass over the mix, not three
        flat = _flat_deficit(material, params)
        texture = (
            None
            if bottomed
            else passband_ripple_db(
                material,
                params,
                diagnosis.noise_floor_hz,
                trend_degree=MIX_TEXTURE_TREND_DEGREE,
                measured=flat,
            )
        )
        low_end = (
            None
            if bottomed
            else low_end_deficit_db(
                material, params, diagnosis.noise_floor_hz, measured=flat
            )
        )
        if infrasonic and not bottomed:
            bottomed = (
                texture is None
                or low_end is None
                or float(np.max(low_end)) <= texture[0]
            )
        if bottomed:
            blockers.append(
                "nothing worth correcting below the mix's plateau: its flat region "
                f"({region[0]:.1f}-{region[1]:.1f} Hz) starts less than "
                f"{params.accept.min_judge_octaves:g} octave above the "
                f"{params.verify_floor_hz:g} Hz judging floor, so there is no low end "
                "beneath it to restore; restoration withheld"
            )
        elif texture is not None and low_end is not None:
            ripple, (edge_low, edge_high) = texture
            deepest = float(np.max(low_end))
            if deepest <= ripple:
                blockers.append(
                    "within the programme's own ripple: the low end's deepest shortfall "
                    f"({deepest:.1f} dB) is no larger than the {ripple:.1f} dB crest-to-trough "
                    f"swing of the passband above it ({edge_low:.0f}-{edge_high:.0f} Hz), "
                    "so it is texture, not a missing low end; restoration withheld"
                )
    if math.isfinite(mix_level):
        judged = judged_band_hz(material, diagnosis, params, envelopes, measured=flat)
        if any(a <= judged[1] and b >= judged[0] for a, b in bands):
            blockers.append(
                "exclusions fragment the judged band; contiguous verification unavailable"
            )
    if bands:
        limitations.append(
            f"authored exclusions {bands}: omitted evidence, zero requested correction"
        )
    if not blockers:
        sub = bass_managed_sum(material, playback=params.playback)
        if sub is None or not np.any(sub):
            blockers.append(
                "playback verification unavailable: silent or absent sub feed"
            )
    limitations.append(params.playback.description())
    limitations.extend(blockers)
    for note in limitations:
        logger.info(note)
    return Analysed(
        params=params,
        identify_params=identify_params,
        diagnosis=diagnosis,
        envelopes=envelopes,
        identification=identification,
        limitations=tuple(limitations),
        blockers=tuple(blockers),
        mix_reference_db=mix_level,
        mix_plateau_hz=region,
        judged_band_hz=judged,
    )


def propose(
    material: Material,
    analysed: Analysed,
    cache_path: "Path | cache.Store | None" = None,
    fresh: bool = False,
    timings: Timings | None = None,
) -> list[Proposal]:
    """Every selected strategy's proposals, each carrying the notes on what bound its target."""
    timings = timings or Timings()
    store = _usable(cache.as_store(cache_path))
    params = analysed.params
    diagnosis = analysed.diagnosis
    envelopes = analysed.envelopes
    identification = analysed.identification
    identify_params = analysed.identify_params
    logger.info("=" * 80)
    logger.info(f"Strategies: {', '.join(params.strategies)}")
    proposals: list[Proposal] = []
    # every strategy that derives (a cached one does not) reads the mix against its own plateau;
    # measured the first time one needs it, then handed to each
    flat: tuple | None = None
    flat_measured = False
    for name in params.strategies:
        strategy = STRATEGIES.get(name)
        if strategy is None:
            raise ValueError(
                f"unknown strategy {name!r}; have {', '.join(sorted(STRATEGIES))}"
            )
        key = (
            None
            if store is None or strategy.cache_modules is None
            else cache.key_for(
                name,
                strategy.cache_modules,
                material,
                params.diagnose,
                params.extraction,
                identify_params,
                strategy.cache_config(params),
            )
        )
        held = None if key is None or fresh else store.load(name, key)
        if held is not None:
            with timings.stage(f"target/{name} (cached)"):
                produced = cache.proposals_from_json(held, Proposal)
        else:
            with timings.stage(f"target/{name}"):
                if not flat_measured:
                    flat, flat_measured = _flat_deficit(material, params), True
                produced = strategy.derive(
                    material,
                    diagnosis,
                    envelopes,
                    identification,
                    params,
                    measured=flat,
                )
                produced = [
                    dataclasses.replace(
                        p, effective_params=repr(strategy.effective_params(params))
                    )
                    for p in produced
                ]
            if key is not None:
                store.store(name, key, cache.proposals_to_json(produced))
        logger.info(f"  {name}: {len(produced)} proposal(s)")
        # a proposal's notes are what bound *its* target; the run's limitations live once, on
        # `Report.evidence_notes`, and the designer response joins the two itself
        proposals.extend(produced)
    return proposals


def run(
    material: Material,
    params: PipelineParams | None = None,
    cache_path: "Path | cache.Store | None" = None,
    fresh: bool = False,
) -> Report:
    """Run diagnosis, evidence-priced target strategies, fitting and acceptance.

    Refuse proposals when programme coverage or spectral evidence is missing.
    Cache reusable analysis by material, parameters and source hashes; publish
    each fitted cascade before verifying it on the modelled sub feed.
    """
    timings = Timings()
    FIT_STATS.reset()
    # checked once, so a build that cannot key a stage warns once, not per stage
    cache_path = _usable(cache.as_store(cache_path))
    analysed = analyse(material, params, cache_path, fresh, timings)
    params = analysed.params
    diagnosis = analysed.diagnosis
    envelopes = analysed.envelopes
    identification = analysed.identification
    if analysed.blockers:
        return Report(
            material,
            diagnosis,
            identification,
            [],
            timings.finish(),
            dataclasses.replace(FIT_STATS),
            accept=params.accept,
            evidence_notes=analysed.limitations,
            mix_reference_db=analysed.mix_reference_db,
            mix_plateau_hz=analysed.mix_plateau_hz,
            judged_band_hz=analysed.judged_band_hz,
            blockers=analysed.blockers,
        )
    proposals = propose(material, analysed, cache_path, fresh, timings)
    if not proposals:
        # the reason to abstain, said as one: no strategy found anything worth correcting
        within = (
            "nothing worth correcting: no strategy's evidence-priced target departs from the "
            f"goal by more than {params.accept.goal_tolerance_db:g} dB"
        )
        return Report(
            material,
            diagnosis,
            identification,
            [],
            timings.finish(),
            dataclasses.replace(FIT_STATS),
            accept=params.accept,
            evidence_notes=(*analysed.limitations, within),
            mix_reference_db=analysed.mix_reference_db,
            mix_plateau_hz=analysed.mix_plateau_hz,
            judged_band_hz=analysed.judged_band_hz,
            blockers=(within,),
        )

    # the same waveform for the over-lift bar and every judge, so built once here; `analyse`
    # builds its own only to see it is not silent, and does not keep it: `Analysed` is
    # pickled whole by the refit probe's state
    with timings.stage("sub_feed"):
        sub = bass_managed_sum(material, playback=params.playback)
        # and so is what verification measures of it before any filter
        unfiltered = (
            None
            if sub is None
            else measure_unfiltered(
                sub,
                float(material.fs),
                params.diagnose,
                params.exclude_bands_hz,
                material.mono_mix,
            )
        )
    needs_fitting = [p for p in proposals if p.filters is None]
    with timings.stage("fit"):
        results = (
            _fit_all(
                needs_fitting,
                params,
                overlift_allowance(
                    material,
                    params,
                    analysed.judged_band_hz,
                    sub_samples=sub,
                    unfiltered=unfiltered,
                ),
            )
            if needs_fitting
            else []
        )
    # a proposal that arrives fitted is `parametric`'s, which `design` scored on its own
    # `residual_band_hz` — the same setting, by `parametric_params`
    shared_band = (
        _fit_band_hz(_placements(needs_fitting, params), params)
        if needs_fitting
        else None
    )
    fitted = dict(
        zip(
            [p.label for p in needs_fitting],
            results,
            strict=True,
        )
    )

    candidates: list[Candidate] = []
    evidence_ceiling = contrast_ceiling_db(analysed.envelopes, params)
    ceiling = evidence_ceiling if params.judge_from_content_edge else None
    for proposal in proposals:
        if proposal.filters is not None:
            answer = (proposal.filters, proposal.residual_db)
            options = [answer]
        else:
            answer, options = fitted[proposal.label]

        applied = _Applied()

        def judge(filters, error, measured, proposal=proposal, applied=applied):
            return _judge(
                proposal.label,
                filters,
                proposal.target_db,
                error,
                material,
                diagnosis,
                params,
                proposal.notes,
                unpriced_target=proposal.unpriced_target_db,
                method=proposal.method,
                effective_params=proposal.effective_params,
                judged_band=analysed.judged_band_hz,
                ceiling_db=ceiling,
                timings=timings,
                measured=measured,
                sub_samples=sub,
                unfiltered=unfiltered,
                applied=applied,
            )

        with timings.stage(f"judge/{proposal.label}"):
            candidates.append(
                _choose_fit(
                    answer, options, judge, lambda c: _lifts_beyond_goal(c, params)
                )
            )
        candidates[-1] = dataclasses.replace(
            candidates[-1],
            evidence_excess=evidence_excess(
                candidates[-1].filters,
                params.realisation,
                evidence_ceiling,
                (
                    float(analysed.envelopes.freqs[0]),
                    float(analysed.envelopes.freqs[-1]),
                ),
                params.exclude_bands_hz,
            ),
            target_fit=(
                None
                if proposal.target_db is None
                else target_fit(
                    candidates[-1].filters,
                    proposal.target_db,
                    params.realisation,
                    params.residual_band_hz
                    if proposal.filters is not None
                    else shared_band,
                    params.fit_tolerance_db,
                )
            ),
        )

    candidates = [
        dataclasses.replace(
            c,
            correction_support_score=correction_evidence_score(
                c.target_db, envelopes, params.confidence_z
            ),
        )
        for c in candidates
    ]
    logger.info(f"Fitting cost: {FIT_STATS}")
    return Report(
        material=material,
        diagnosis=diagnosis,
        identification=identification,
        candidates=candidates,
        timings=timings.finish(),
        # a copy: the next run resets the process-wide counter, and a report is kept
        fit_stats=dataclasses.replace(FIT_STATS),
        accept=params.accept,
        evidence_notes=analysed.limitations,
        mix_reference_db=analysed.mix_reference_db,
        mix_plateau_hz=analysed.mix_plateau_hz,
        judged_band_hz=analysed.judged_band_hz,
    )


def measure_headroom(
    material: Material,
    filters: list[BiquadSpec],
    params: PipelineParams,
    *,
    sub_samples: np.ndarray | None = None,
    waveform: np.ndarray | None = None,
) -> Headroom:
    """Measure peak clipping after the published cascade on the sub feed.

    Apply the quantised device transfer to the bass-managed waveform and
    report the non-positive gain offset needed to keep its peak below full scale.
    `waveform` is that transfer already applied, ring-out included (`device_waveform(...,
    include_tail=True)` on the same feed), when the caller has it.
    """
    sub = (
        sub_samples
        if sub_samples is not None
        else bass_managed_sum(material, playback=params.playback)
    )
    reason = None
    peak = None
    offset = math.nan
    if sub is None:
        reason = "no channel decomposition"
    elif not np.isfinite(sub).all():
        reason = "non-finite sub-feed samples"
    else:
        try:
            filtered = (
                waveform
                if waveform is not None
                else device_waveform(
                    filters,
                    sub,
                    float(material.fs),
                    params.realisation,
                    include_tail=True,
                )
            )
            if not np.isfinite(filtered).all():
                raise ValueError("non-finite device waveform")
            peak = waveform_peak(filtered)
            offset = min(-20.0 * math.log10(peak), 0.0) if peak > 0 else 0.0
        except ValueError as unavailable:
            reason = str(unavailable)
            logger.warning(f"Headroom unavailable: {reason}")
    return Headroom(
        offset, peak, params.playback, params.realisation, float(material.fs), reason
    )


def required_gain_reduction_db(
    material: Material, filters: list[BiquadSpec], params: PipelineParams
) -> float:
    """Compatibility scalar; `measure_headroom` also retains assumptions and unavailable reasons."""
    return measure_headroom(material, filters, params).offset_db


def judged_band_hz(
    material: Material,
    diagnosis: Diagnosis,
    params: PipelineParams,
    envelopes=None,
    *,
    measured=None,
) -> tuple[float, float]:
    """Set one verification band from mix evidence for all candidates.

    Start no lower than the mix tracking floor; extend the upper edge to the
    first settled end of its plateau-relative deficit. A shared band keeps
    candidate shape measurements comparable. With `judge_from_content_edge` and the
    envelopes to measure it from, start no lower than the content edge either. `measured` is
    `_flat_deficit(material, params)` when the caller already has it.
    """
    low = params.verify_floor_hz
    floor = diagnosis.noise_floor_hz
    if not math.isnan(floor):
        low = max(low, floor)
    if measured is None:
        measured = _flat_deficit(material, params)
    if measured is None:
        raise ValueError("no usable contiguous mix plateau")
    top = _judged_top_hz(measured[-1], params, floor)
    if params.judge_from_content_edge and envelopes is not None:
        edge = content_edge_hz(
            material, diagnosis, envelopes, params, (low, top), measured=measured
        )
        if edge > low:
            low = edge
            top = min(
                max(top, low * 2.0**params.accept.min_judge_octaves),
                float(DESIGN_GRID[-1]),
            )
    return low, top


def contrast_ceiling_db(envelopes, params: PipelineParams) -> np.ndarray:
    """The boost the title's own loud-quiet contrast licenses, on the design grid.

    Missing or excluded bins license zero. What `priced_by_evidence` clips every target to.
    """
    ceiling = np.interp(
        DESIGN_GRID,
        envelopes.freqs,
        envelopes.boost_ceiling(params.confidence_z),
        left=0.0,
        right=0.0,
    )
    ceiling[~unexcluded(DESIGN_GRID, params.exclude_bands_hz)] = 0.0
    return ceiling


def content_edge_hz(
    material: Material,
    diagnosis: Diagnosis,
    envelopes,
    params: PipelineParams,
    band_hz: tuple[float, float],
    *,
    measured=None,
) -> float:
    """Lowest frequency, down from the top of the band, where contrast licenses the deficit.

    Below it the correction is bounded by contrast rather than by what is missing: the
    programme is drowning in the quiet floor, and a correct correction falls into that floor
    with it, however steeply. The band's own lower edge when contrast licenses the deficit
    all the way down to it. `measured` is `_flat_deficit(material, params)` when the caller
    already has it.
    """
    deficit = low_end_deficit_db(
        material, params, diagnosis.noise_floor_hz, measured=measured
    )
    if deficit is None:
        return band_hz[0]
    held, _ = _held_below_floor(deficit, diagnosis.noise_floor_hz)
    licensed = contrast_ceiling_db(envelopes, params) >= (
        held - params.accept.decision_quantum_db
    )
    inside = (DESIGN_GRID >= band_hz[0]) & (DESIGN_GRID <= band_hz[1])
    index = int(np.flatnonzero(inside)[-1])
    while index >= 0 and inside[index] and licensed[index]:
        index -= 1
    if index < 0 or not inside[index]:
        # licensed all the way down: the band's own edge stands, not the grid bin above it
        return band_hz[0]
    return float(DESIGN_GRID[index + 1])


def _within_ceiling(
    verdict: Verdict,
    correction: Correction,
    ceiling_db: np.ndarray,
    params: PipelineParams,
) -> Verdict:
    """Below the judged band, a cascade may boost no more than contrast licenses.

    With `judge_from_content_edge` the shape clauses are silent below the content edge, so
    this is what stops a cascade lifting the quiet floor there. From the bottom of the design
    range: under it the ceiling reads zero only because nothing was measured.
    """
    below = (correction.freqs >= params.lowest_frequency_hz) & (
        correction.freqs < correction.band_hz[0]
    )
    if not below.any():
        return verdict
    gain = (correction.after_db - correction.before_db)[below]
    allowed = np.interp(correction.freqs[below], DESIGN_GRID, ceiling_db)
    excess = gain - allowed
    worst = int(np.argmax(excess))
    # the worst excess, against `level_tolerance_db` (`Verdict.margins`)
    margins = {**verdict.margins, "contrast": float(excess[worst])}
    if excess[worst] <= params.accept.level_tolerance_db:
        return dataclasses.replace(verdict, margins=margins)
    return dataclasses.replace(
        verdict,
        margins=margins,
        passed=False,
        failures=[
            *verdict.failures,
            (
                f"boosts {correction.freqs[below][worst]:.1f} Hz by {gain[worst]:.1f} dB "
                f"where contrast licenses {allowed[worst]:.1f} — lifting the quiet floor, "
                "not content"
            ),
        ],
    )


def _choose_fit(
    answer: tuple[list[BiquadSpec], float],
    options: list[tuple[list[BiquadSpec], float]],
    judge,
    worth,
) -> Candidate:
    """The first of `options` the judge passes, fewest sections first; else `answer` (TODO 32).

    `options` are the fits within the fitter's own residual bar of its answer: it cannot tell
    them apart, and which one it returns turns on digits nobody would defend. Row 28's 0.01 dB
    quantisation of the fit's input left 14 library titles' targets untouched and swapped each
    one's cascade for another as good by that measure that failed the judge, and the others
    the same way the other way. Choosing among them by what the judge checks is choosing on
    something meaningful, and the fewest sections first is the fitter's own preference
    (`_Escalation.settle`). When none passes, the fitter's answer is what is reported, as
    before. `judge(filters, error, measured)` judges one; each option is judged without
    headroom, and only the one kept is measured in full.

    An option other than the answer must also be `worth` keeping (`_lifts_beyond_goal`): lift
    the judged band by more than the goal tolerance somewhere, the bar a target must clear to
    be proposed at all (`_worth_correcting`), applied to what the cascade delivers. A search over options gives a
    marginal title more chances to pass, and without it the one that did was a 0.98 dB shelf
    that cleared the slot check on its own Q's overshoot, where every other fit of that ~1 dB
    target failed it.
    """
    seen: list[dict] = []

    def entry(filters, error, judged: Candidate | None = None, kept: bool = False):
        found = {
            "sections": len(filters),
            "error_db": float(error),
            "answer": filters is answer[0],
            "kept": kept,
        }
        if judged is not None:
            found |= {
                "passed": bool(judged.verdict.passed),
                "failures": list(judged.verdict.failures),
                "margins": dict(judged.verdict.margins),
                "lift_db": _lift_db(judged),
            }
        return found

    if len(options) > 1:
        for index, (filters, error) in enumerate(options):
            judged = judge(filters, error, False)
            usable = judged.verdict.passed and (filters is answer[0] or worth(judged))
            seen.append(entry(filters, error, judged, kept=usable))
            if not usable:
                continue
            seen += [entry(f, e) for f, e in options[index + 1 :]]
            kept = dataclasses.replace(
                judge(filters, error, True), fit_options=tuple(seen)
            )
            if filters is answer[0]:
                return kept
            return dataclasses.replace(
                kept,
                target_notes=(
                    *kept.target_notes,
                    (
                        f"fit: {len(filters)} section(s) at {error:.2f} dB, one of "
                        f"{len(options)} fits within the residual bar of the fitter's "
                        f"{len(answer[0])}-section answer at {answer[1]:.2f} dB, which the "
                        "judge does not pass"
                    ),
                ),
            )
    kept = judge(*answer, True)
    if not seen:
        seen = [entry(*answer, kept)]
    seen = [{**e, "kept": e["answer"]} for e in seen]
    return dataclasses.replace(kept, fit_options=tuple(seen))


def _lift_db(candidate: Candidate) -> float:
    """The published cascade's greatest gain in the judged band; -inf for an empty band."""
    low, high = candidate.correction.band_hz
    band = (DESIGN_GRID >= low) & (DESIGN_GRID <= high)
    if not band.any():
        return -math.inf
    gain = magnitude_db(
        biquad_sos(candidate.filters, PUBLISH_FS), DESIGN_GRID, PUBLISH_FS
    )
    return float(np.max(gain[band]))


def _lifts_beyond_goal(candidate: Candidate, params: PipelineParams) -> bool:
    """Whether the published cascade lifts the judged band by more than the goal tolerance."""
    return _lift_db(candidate) > params.accept.goal_tolerance_db


@dataclass(slots=True)
class _Applied:
    """The cascade `_judge` last put through the sub feed, and what that measured.

    `_choose_fit` judges the fit it keeps twice, the second time only for headroom, so the
    second judge reads both off here rather than filtering the feed and measuring it again.
    One for each proposal: the target, band and feed the correction was measured with are
    then the same by construction, and the cascade is all there is to check. It keeps the
    last cascade alone, because a waveform is 51 MB on a two-hour title.
    """

    filters: list[BiquadSpec] | None = None
    waveform: np.ndarray | None = None
    """The filtered feed with its ring-out; `None` for a cascade that has none (unstable)."""
    correction: Correction | None = None


def _judge(
    label: str,
    filters: list[BiquadSpec],
    target: np.ndarray | None,
    error: float,
    material: Material,
    diagnosis: Diagnosis,
    params: PipelineParams,
    target_notes: tuple[str, ...] = (),
    unpriced_target: np.ndarray | None = None,
    method: DesignMethod | None = None,
    effective_params: str | None = None,
    judged_band: tuple[float, float] | None = None,
    ceiling_db: np.ndarray | None = None,
    timings: Timings | None = None,
    measured: bool = True,
    sub_samples: np.ndarray | None = None,
    unfiltered: Unfiltered | None = None,
    applied: _Applied | None = None,
) -> Candidate:
    """Publish, verify and assess one proposed cascade.

    Round its parameters, apply the quantised device response to the sub feed,
    measure headroom, then test the corrected curve against both the priced
    target and material-based safeguards. Unless `measured`, the clipping figure is skipped:
    it is never gated, so the verdict is the same, and it is most of a judge's cost.
    `sub_samples` is the sub feed and `unfiltered` its `measure_unfiltered`, when the caller
    already has them: the same for every candidate, so `run` builds them once rather than
    once a judge. `applied` carries one proposal's last filtered feed and correction from one
    judge to the next, so judging the same cascade again measures only what the first did not.
    """
    optimiser_filters = filters
    filters = publication_filters(filters)
    timings = timings or Timings()
    with timings.detail("judge.sub_feed"):
        sub = (
            sub_samples
            if sub_samples is not None
            else bass_managed_sum(material, playback=params.playback)
        )
    if sub is None:
        raise ValueError("playback verification unavailable: no channel decomposition")
    with timings.detail("judge.verify"):
        if applied is not None and applied.filters == filters:
            tailed, correction = applied.waveform, applied.correction
        else:
            # One filtered waveform for verify and headroom: the head of the ring-out one is
            # the same samples verify would filter for itself. Left to each when there is none
            # to be had (an unstable cascade), so their own reasons stand.
            tailed = None
            if measured or applied is not None:
                try:
                    tailed = device_waveform(
                        filters,
                        sub,
                        float(material.fs),
                        params.realisation,
                        include_tail=True,
                    )
                except ValueError:
                    tailed = None
            correction = verify(
                filters,
                sub,
                float(material.fs),
                # the same for every candidate, so `run` passes the one `analyse` found
                band_hz=judged_band or judged_band_hz(material, diagnosis, params),
                diagnose_params=params.diagnose,
                exclude_bands_hz=params.exclude_bands_hz,
                accept_params=params.accept,
                realisation=params.realisation,
                priced_target_db=target,
                reference_samples=material.mono_mix,
                playback_model=params.playback.description(),
                unfiltered=unfiltered,
                corrected=None if tailed is None else tailed[: len(sub)],
            )
            if applied is not None:
                applied.filters = filters
                applied.waveform = tailed
                applied.correction = correction
    if measured:
        with timings.detail("judge.headroom"):
            headroom = measure_headroom(
                material, filters, params, sub_samples=sub, waveform=tailed
            )
    else:
        headroom = Headroom(
            0.0,
            None,
            params.playback,
            params.realisation,
            float(material.fs),
            "not measured: a fit judged only to choose among near-equal ones",
        )
    with timings.detail("judge.assess"):
        verdict = assess(
            filters,
            correction,
            diagnosis.noise_floor_hz,
            params.accept,
            params.realisation,
            filter_floor_hz=diagnosis.filter_floor_hz,
            required_offset_db=headroom.offset_db,
            target_db=target,
            # the band `_fit_all` let this target's sections be placed in: a section is credited
            # for work the fitter asked of it, not only for work inside the judged band
            contribution_band_hz=(
                None
                if target is None
                else correction_band_hz(target, DESIGN_GRID, params.lowest_frequency_hz)
            ),
        )
    if ceiling_db is not None:
        verdict = _within_ceiling(verdict, correction, ceiling_db, params)
    verdict.notes.append(
        f"verification transfer: published quantised device at {params.realisation.fs:g} Hz; "
        f"sub output from {material.fs:g} Hz extraction, relative to unchanged playback baseline; "
        "headroom uses the same transfer with ring-out and 16x peak interpolation"
    )
    verdict.notes.append(headroom.summary())
    verdict.notes.append(headroom.assumptions())
    logger.info(f"  {label}: {verdict}")
    for note in target_notes:
        logger.info(f"    {note}")
    return Candidate(
        label=label,
        filters=filters,
        target_db=target if target is not None else np.zeros_like(DESIGN_GRID),
        unpriced_target_db=unpriced_target,
        fit_error_db=error,
        optimiser_filters=optimiser_filters,
        correction=correction,
        verdict=verdict,
        headroom=headroom,
        target_notes=target_notes,
        method=method,
        effective_params=effective_params,
    )
