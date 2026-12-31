"""Strategies are first-class and interchangeable.

Each derives a target its own way; all are fitted and judged identically, so their outputs are
comparable and the acceptance model rather than a preference decides between them.
"""

import dataclasses
from types import SimpleNamespace

import numpy as np
import pytest

from beqforge.extraction import extract
from beqforge.pipeline import (
    DESIGN_GRID,
    STRATEGIES,
    PipelineParams,
    Proposal,
    Strategy,
    flatten_targets,
    run,
)
from tests.test_design_diagnose import (
    FS,
    high_passed,
    material_from,
)
from tests.test_design_diagnose import (
    scened_noise as _scened_noise,
)


def scened_noise(seed, samples):
    """Include shared quiet scenes so target tests have measured contrast (R1)."""
    loud = _scened_noise(seed, samples).reshape(-1, int(10 * FS))
    quiet = loud[:, : int(5 * FS)] * 1e-4
    return np.concatenate((loud, quiet), axis=1).ravel()


@pytest.fixture(scope="module")
def walled():
    samples = int(FS * 300.0)
    return material_from(
        {
            "L": scened_noise(20, samples),
            "C": scened_noise(21, samples),
            "LFE": high_passed(scened_noise(22, samples), 22.0, order=6),
        }
    )


def test_every_registered_strategy_has_the_same_signature(walled) -> None:
    from beqforge.diagnose import diagnose

    diagnosis = diagnose(walled)
    envelopes = extract(walled.mono_mix, float(walled.fs))
    params = PipelineParams()
    for name, strategy in STRATEGIES.items():
        assert isinstance(strategy, Strategy), name
        produced = strategy.derive(walled, diagnosis, envelopes, None, params)
        assert isinstance(produced, list), name
        for proposal in produced:
            assert isinstance(proposal, Proposal), name
            assert proposal.label
            assert (proposal.target_db is not None) or (proposal.filters is not None)


def test_flatten_proposes_a_target_that_inverts_the_measured_response(walled) -> None:
    from beqforge.diagnose import diagnose

    diagnosis = diagnose(walled)
    envelopes = extract(walled.mono_mix, float(walled.fs))
    proposals = flatten_targets(walled, diagnosis, envelopes, None, PipelineParams())
    assert len(proposals) == 1
    target = proposals[0].target_db
    from beqforge.pipeline import DESIGN_GRID

    # boost where the material is attenuated, none where it is not
    assert np.interp(8.0, DESIGN_GRID, target) > np.interp(30.0, DESIGN_GRID, target)
    assert np.interp(60.0, DESIGN_GRID, target) == pytest.approx(0.0, abs=0.01)


def test_an_unknown_strategy_is_refused(walled) -> None:
    with pytest.raises(ValueError, match="unknown strategy"):
        run(walled, PipelineParams(strategies=("nonesuch",)))


def test_a_single_strategy_can_be_selected(walled) -> None:
    report = run(
        walled,
        PipelineParams(strategies=("flatten",), max_sections=1, fit_seeds=(0,)),
    )
    assert report.candidates
    assert all(c.label.startswith("flatten") for c in report.candidates)


def test_the_flatten_target_stops_without_a_step(walled) -> None:
    """A target is what the fit is scored against, so it must be followable.

    The mix keeps falling above the reference and that fall is programme, not deficit, so the
    target has to stop. Stopping it with a hard zero left a step across a single grid point —
    0.58, 0.69 and 1.08 dB on the three real titles — inside the band the residual is scored
    over. No biquad cascade follows a step 0.55 Hz wide, so the minimax residual was bounded
    below by half of it and the fit could never stop early: on the third title three sections
    reached 0.532 dB against a 0.5 target with the cut, and 0.432 with the taper.
    """
    from beqforge.diagnose import diagnose

    diagnosis = diagnose(walled)
    envelopes = extract(walled.mono_mix, float(walled.fs))
    target = flatten_targets(walled, diagnosis, envelopes, None, PipelineParams())[
        0
    ].target_db

    # where it stops is derived from the material now, so the test finds it rather than
    # naming it: the taper's endpoint is the top of the non-zero target
    live = np.flatnonzero(target > 1e-9)
    stop = DESIGN_GRID[live[-1]]
    anchor = stop / PipelineParams().flatten_taper_ratio
    steps = np.abs(np.diff(target))
    # the taper's own span only. Below the anchor the target is still following the
    # correction, where a step is the rolloff and not a truncation.
    tapering = (DESIGN_GRID >= anchor * 0.9) & (DESIGN_GRID <= stop)
    assert steps[tapering[:-1]].max() < 0.25, "the target still stops with a step"
    assert np.interp(stop * 1.1, DESIGN_GRID, target) == pytest.approx(0.0, abs=1e-9)


def test_the_taper_does_not_reach_into_the_correction(walled) -> None:
    """It has to stop the target, not shrink it."""
    from beqforge.diagnose import diagnose

    diagnosis = diagnose(walled)
    envelopes = extract(walled.mono_mix, float(walled.fs))
    params = PipelineParams()
    target = flatten_targets(walled, diagnosis, envelopes, None, params)[0].target_db
    live = np.flatnonzero(target > 1e-9)
    assert target[: live[-1]].max() > 1.0, "the correction itself has gone"
    # and it survives well under the stop, not only at its shoulder
    assert np.interp(15.0, DESIGN_GRID, target) > 1.0


def test_flatten_stops_where_the_material_stops_being_short() -> None:
    """The anchor moves with the corner, because it is derived rather than named.

    `flatten_reference_hz` was 40.0 for every title, justified as "above the knee, below bass
    management" — the sentence §3.1 had to remove from the channel reference. A wall an octave
    higher must push the correction an octave higher with it.
    """
    from beqforge.diagnose import diagnose

    samples = int(FS * 300.0)

    def walled_at(corner: float):
        return material_from(
            {
                "L": 0.01 * scened_noise(30, samples),
                "C": 0.01 * scened_noise(31, samples),
                "LFE": high_passed(scened_noise(32, samples), corner, order=6),
            }
        )

    def stop_hz(corner: float) -> float:
        material = walled_at(corner)
        envelopes = extract(material.mono_mix, float(material.fs))
        target = flatten_targets(
            material, diagnose(material), envelopes, None, PipelineParams()
        )[0].target_db
        return float(DESIGN_GRID[np.flatnonzero(target > 1e-9)[-1]])

    assert stop_hz(44.0) > stop_hz(18.0) * 1.3


def test_flatten_does_not_read_the_high_frequency_fall_as_deficit() -> None:
    """Referenced to a plateau level, the mix drops below it again above the plateau's top.

    That return is programme, not deficit. The anchor is the *first* upward crossing into
    nothing for exactly this reason, so nothing above it may reach the target.
    """
    from beqforge.diagnose import diagnose

    samples = int(FS * 300.0)
    material = material_from(
        {
            "L": scened_noise(40, samples),
            "C": scened_noise(41, samples),
            "LFE": high_passed(scened_noise(42, samples), 22.0, order=6),
        }
    )
    envelopes = extract(material.mono_mix, float(material.fs))
    target = flatten_targets(
        material, diagnose(material), envelopes, None, PipelineParams()
    )[0].target_db
    assert np.all(target[DESIGN_GRID > 120.0] == 0.0)


def test_the_restore_caps_share_what_does_not_depend_on_the_cap(walled) -> None:
    """A cap changes only the ceiling on the boost, so the transforms under it are shared.

    Sharing them must not change any target — this is three forward and three inverse
    transforms of a two-hour signal collapsing to one each, not a different calculation.
    """
    from beqforge.diagnose import diagnose
    from beqforge.pipeline import _Restoration, counterfactual_target

    diagnosis = diagnose(walled)
    if not diagnosis.filtered_channels:
        pytest.skip("no channel is filtered, so there is nothing to restore")
    params = PipelineParams()
    shared = _Restoration(walled, diagnosis)
    for cap in params.restore_caps_db:
        alone = counterfactual_target(walled, diagnosis, cap, params)
        pooled = counterfactual_target(walled, diagnosis, cap, params, shared)
        assert np.array_equal(alone, pooled), f"cap {cap}"


def test_a_cap_that_restores_what_another_did_is_not_restored_again(
    walled, monkeypatch
) -> None:
    """A cap reaches the restoration only through each channel's boost curve.

    Where a cap's curves equal an earlier cap's (it binds nowhere), `counterfactual_targets`
    reuses that restoration rather than rebuilding it, and every cap's unpriced target is
    still the one `counterfactual_target` builds for it alone.
    """
    from beqforge import pipeline
    from beqforge.diagnose import diagnose
    from beqforge.extraction import extract

    diagnosis = diagnose(walled)
    names = pipeline.channels_missing_low_end(walled, PipelineParams())
    if not names:
        pytest.skip("no channel is missing its low end, so there is nothing to restore")
    # caps far above any deficit bind nowhere, so all but the first repeat it
    params = PipelineParams(restore_caps_db=(25.0, 200.0, 300.0, 400.0))
    restoration = pipeline._Restoration(walled, diagnosis, params.playback, names)
    boosts = [
        pipeline._restoration_boosts(diagnosis, cap, params, restoration)
        for cap in params.restore_caps_db
    ]
    distinct = sum(
        not any(
            b.keys() == earlier.keys()
            and all(np.array_equal(b[n], earlier[n]) for n in b)
            for earlier in boosts[:i]
        )
        for i, b in enumerate(boosts)
    )
    assert distinct < len(boosts), "the test needs a cap that binds nowhere"

    built, unpriced = [], []
    real_restored, real_priced = pipeline._restored_target, pipeline.priced_by_evidence

    def counted(*args, **kwargs):
        built.append(1)
        return real_restored(*args, **kwargs)

    def priced(target, *args, **kwargs):
        unpriced.append(target)
        return real_priced(target, *args, **kwargs)

    monkeypatch.setattr(pipeline, "_restored_target", counted)
    monkeypatch.setattr(pipeline, "priced_by_evidence", priced)
    envelopes = extract(walled.mono_mix, float(walled.fs))
    pipeline.counterfactual_targets(walled, diagnosis, envelopes, None, params)
    assert len(built) == distinct
    assert len(unpriced) == len(params.restore_caps_db)
    monkeypatch.undo()
    for cap, target in zip(params.restore_caps_db, unpriced, strict=True):
        alone = pipeline.counterfactual_target(walled, diagnosis, cap, params)
        assert np.array_equal(alone, target), f"cap {cap}"


@pytest.mark.parametrize("excluded", [(), ((18.0, 22.0),)])
def test_channels_are_restored_together_as_they_would_be_one_by_one(
    walled, monkeypatch, excluded
) -> None:
    """The lifts are summed as spectra and transformed back once a cap, not once a channel.

    Checked against each channel lifted in the time domain on its own. The two agree to
    rounding, not bit for bit: the sum is taken in another order.
    """
    import dataclasses

    from beqforge import pipeline
    from beqforge.diagnose import diagnose, unexcluded

    channels = {}
    for name, samples in walled.channels.items():
        channels |= {name: samples, f"{name}2": 0.5 * samples}
    material = dataclasses.replace(
        walled, channels=channels, mono_mix=sum(channels.values())
    )
    params = PipelineParams(exclude_bands_hz=excluded)
    diagnosis = diagnose(material)
    restoration = pipeline._Restoration(
        material, diagnosis, params.playback, list(channels)
    )
    freqs = diagnosis.freqs
    knees = dict(zip(channels, np.linspace(20.0, 60.0, len(channels)), strict=True))
    boosts = {
        name: np.where(freqs < knee, np.linspace(12.0, 6.0, len(freqs)), 0.0)
        for name, knee in knees.items()
    }
    # a channel whose boost was all above its knee adds nothing
    boosts[next(iter(channels))] = np.zeros_like(freqs)

    expected = material.mono_mix.copy()
    for name, boost in boosts.items():
        spectrum = np.fft.rfft(channels[name], restoration.length)
        gain = np.interp(restoration.bins, freqs, boost, left=boost[0], right=0.0)
        gain[~unexcluded(restoration.bins, excluded)] = 0.0
        lifted = np.fft.irfft(spectrum * 10 ** (gain / 20), n=restoration.length)
        expected += restoration.gains[name] * (
            lifted[: len(material.mono_mix)] - channels[name]
        )

    seen, transforms = [], []
    real_change, real_irfft = pipeline.supported_mix_change, np.fft.irfft

    def change(before, after, *args):
        seen.append(after)
        return real_change(before, after, *args)

    def irfft(*args, **kwargs):
        transforms.append(1)
        return real_irfft(*args, **kwargs)

    monkeypatch.setattr(pipeline, "supported_mix_change", change)
    monkeypatch.setattr(np.fft, "irfft", irfft)
    pipeline._restored_target(material, freqs, boosts, params, restoration)
    assert len(transforms) == 1
    scale = np.max(np.abs(expected))
    assert np.max(np.abs(expected - material.mono_mix)) > 0.1 * scale
    np.testing.assert_allclose(seen[0], expected, rtol=0, atol=1e-12 * scale)


def test_a_restoration_takes_the_mix_spectrum_its_caller_measured(walled) -> None:
    """...unless the playback model rebuilds the mix, which that spectrum is not of."""
    import dataclasses

    from beqforge import pipeline
    from beqforge.diagnose import diagnose, mean_spectrum

    diagnosis = diagnose(walled)
    given = mean_spectrum(walled.mono_mix, walled.fs)[1]
    playback = PipelineParams().playback
    shared = pipeline._Restoration(walled, diagnosis, playback, [], mix_db=given)
    assert shared.before_db is given
    assert np.array_equal(
        pipeline._Restoration(walled, diagnosis, playback, []).before_db, given
    )
    louder = dataclasses.replace(playback, main_gain_db=playback.main_gain_db + 6.0)
    rebuilt = pipeline._Restoration(walled, diagnosis, louder, [], mix_db=given)
    assert np.array_equal(rebuilt.before_db, mean_spectrum(rebuilt.mix, walled.fs)[1])
    assert not np.array_equal(rebuilt.before_db, given)


def test_the_mix_is_measured_once_in_analyse_and_once_for_every_strategy(
    walled, monkeypatch
) -> None:
    """One `_flat_deficit` of the mix in `analyse` and one in `propose`, not one per reader.

    Each reader is handed the measurement as it would have taken it, so what comes out is the
    same: the targets, the judged band (and the content edge it reads) and the blockers.
    """
    from beqforge import pipeline

    real = pipeline._flat_deficit
    mixes = []

    def counted(material, params):
        if material is walled:
            mixes.append(1)
        return real(material, params)

    monkeypatch.setattr(pipeline, "_flat_deficit", counted)
    params = PipelineParams(strategies=("flatten", "counterfactual"))
    analysed = pipeline.analyse(walled, params)
    assert not analysed.blockers and analysed.judged_band_hz is not None
    assert len(mixes) == 1
    mixes.clear()
    proposals = pipeline.propose(walled, analysed)
    assert proposals and len(mixes) == 1
    monkeypatch.undo()

    params = analysed.params
    measured = real(walled, params)
    for name in ("flatten", "counterfactual", "parametric"):
        alone = STRATEGIES[name].derive(
            walled,
            analysed.diagnosis,
            analysed.envelopes,
            analysed.identification,
            params,
        )
        shared = STRATEGIES[name].derive(
            walled,
            analysed.diagnosis,
            analysed.envelopes,
            analysed.identification,
            params,
            measured=measured,
        )
        assert len(alone) == len(shared), name
        for a, b in zip(alone, shared, strict=True):
            assert a.label == b.label
            assert np.array_equal(a.target_db, b.target_db), name
            assert np.array_equal(a.unpriced_target_db, b.unpriced_target_db), name
    for edge in (False, True):
        at_edge = dataclasses.replace(params, judge_from_content_edge=edge)
        assert pipeline.judged_band_hz(
            walled, analysed.diagnosis, at_edge, analysed.envelopes
        ) == pipeline.judged_band_hz(
            walled, analysed.diagnosis, at_edge, analysed.envelopes, measured=measured
        )
        assert pipeline.content_edge_hz(
            walled, analysed.diagnosis, analysed.envelopes, at_edge, (5.0, 40.0)
        ) == pipeline.content_edge_hz(
            walled,
            analysed.diagnosis,
            analysed.envelopes,
            at_edge,
            (5.0, 40.0),
            measured=measured,
        )


def test_counterfactual_re_sums_under_the_playback_model(walled) -> None:
    """T1: the restored mix is weighted the way the sub feed is judged.

    It used to re-sum with the module constants whatever `--lfe-gain-db`/`--main-gain-db`
    said, while verification and headroom used the playback model. A common gain cancels (the
    deficit is plateau-relative), so only the LFE-to-mains ratio may move the target.
    """
    import dataclasses

    from beqforge.diagnose import diagnose
    from beqforge.pipeline import counterfactual_target

    diagnosis = diagnose(walled)
    if not diagnosis.filtered_channels:
        pytest.skip("no channel is filtered, so there is nothing to restore")
    params = PipelineParams()

    def under(**gains) -> np.ndarray:
        playback = dataclasses.replace(params.playback, **gains)
        return counterfactual_target(
            walled, diagnosis, 25.0, dataclasses.replace(params, playback=playback)
        )

    base = counterfactual_target(walled, diagnosis, 25.0, params)
    assert np.array_equal(under(main_gain_db=-26.2, lfe_gain_db=-16.2), base)
    louder_lfe = under(lfe_gain_db=-4.2)
    assert np.max(np.abs(louder_lfe - base)) > 0.1


def test_parametric_fits_from_the_same_seeds_as_every_other_candidate() -> None:
    """`design` inherited `fit_minimal_biquads`' own default and so fitted from three seeds.

    Every other candidate fits from `PipelineParams.fit_seeds`. The parametric route reaching
    the fitter without a `seeds` argument made it three times the optimiser of anything else,
    for the strategy that is rejected on all four titles — a quarter of a run.
    """
    from beqforge.design import DesignParams

    params = PipelineParams(fit_seeds=(0, 1, 2, 3))
    assert DesignParams().fit_seeds == PipelineParams().fit_seeds
    # and the pipeline hands its own choice down rather than letting the default stand
    from beqforge.pipeline import parametric_params

    assert parametric_params(params).fit_seeds == (0, 1, 2, 3)


def test_section_placement_follows_the_target_not_a_fixed_ceiling(monkeypatch) -> None:
    """A correction above 40 Hz must be allowed a section above 40 Hz.

    `_fit_all` used to hand every proposal of every title the literal `(5.0, 40.0)`, which
    hard-bounds each section's centre frequency. Measured on the eight records on hand, every
    title whose `flatten` target fitted under that ceiling accepted a filter and every title
    whose target reached past it had its sections pinned against it. Blazing Saddles needs
    23 dB at 50 Hz and got four sections crowded into 29-40 Hz.
    """
    from beqforge import pipeline

    captured: list = []

    def spy(requests, *args, **kwargs):
        captured.append((requests, kwargs))
        return [(([], 0.0), [([], 0.0)]) for _ in requests]

    monkeypatch.setattr(pipeline, "fit_near_equal_all", spy)

    # one low-frequency target, one that lives where the old ceiling was not
    low = np.where(DESIGN_GRID <= 20.0, 12.0, 0.0)
    high = np.where((DESIGN_GRID >= 40.0) & (DESIGN_GRID <= 70.0), 12.0, 0.0)
    params = PipelineParams()
    pipeline._fit_all(
        [Proposal("low", target_db=low), Proposal("high", target_db=high)], params
    )

    requests, kwargs = captured[0]
    bands = {r.label: r.placement_band_hz for r in requests}
    # the ceiling tracks the target rather than a constant: both are widened by the same
    # `WIDEN_OCTAVES`, so the low target's sits below the high one's in the same ratio their
    # corrections do. Asserting an absolute figure here would just restate the widening.
    assert bands["low"][1] < bands["high"][1] / 2.0, (
        f"the ceiling should follow the correction: {bands['low']} vs {bands['high']}"
    )
    assert bands["high"][0] > 30.0, (
        f"a 40-70 Hz target must not place sections at 5 Hz: {bands['high']}"
    )
    assert bands["high"][1] > 70.0, (
        f"a 40-70 Hz target must be allowed a section above 40 Hz: {bands['high']}"
    )
    for band in bands.values():
        assert band[0] >= params.lowest_frequency_hz, band

    # evaluate wide, place narrow: the scored band has to contain every placement band
    scored = kwargs["band_hz"]
    assert scored[1] >= max(high for _, high in bands.values()), scored


def test_the_judged_band_starts_at_the_measured_noise_floor() -> None:
    """§6.2's "should be derived, not defaulted", for the edge that can be.

    `flatten` deliberately holds its target flat below the noise floor, on evidence. Judging
    down to 5.0 Hz regardless then failed the candidate for not having corrected there —
    Nocturnal Animals' candidate reads +2.84 dB/oct and -3.4 dB over 5-45 Hz and +0.97 and -1.9
    over its own 19.8-45 Hz. Same filter, judged where its material exists.
    """
    import math
    from dataclasses import replace

    from beqforge.diagnose import Diagnosis
    from beqforge.pipeline import judged_band_hz
    from tests.test_design_diagnose import FS, material_from, scened_noise

    params = PipelineParams()
    samples = int(FS * 120.0)
    # flat material, so the top edge has no deficit to follow and stays nominal
    material = material_from(
        {"C": scened_noise(5, samples), "LFE": scened_noise(6, samples)}
    )
    bare = Diagnosis(freqs=np.array([1.0]), mix_db=np.array([0.0]), channels={})

    floored = replace(bare, noise_floor_hz=19.8)
    assert judged_band_hz(material, floored, params)[0] == 19.8

    # NaN means content was found all the way down, so the bottom does not move
    unfloored = replace(bare, noise_floor_hz=math.nan)
    assert judged_band_hz(material, unfloored, params)[0] == params.verify_floor_hz

    # and a floor below the nominal bottom cannot widen the band past what was measured
    shallow = replace(bare, noise_floor_hz=2.0)
    assert judged_band_hz(material, shallow, params)[0] == params.verify_floor_hz

    # the band is always at least min_judge_octaves wide, whatever the anchor
    for d in (floored, unfloored, shallow):
        low, high = judged_band_hz(material, d, params)
        assert high >= low * 2.0**params.accept.min_judge_octaves - 1e-9


def test_the_counterfactual_target_ends_where_its_deficit_does(walled) -> None:
    """The removed fixed share band must never set the target endpoint.

    That hard zero at 35 Hz made the whole strategy incapable on any title whose knee is higher
    — Blazing Saddles at 44.4 Hz and Alien at 34.4-48.1 Hz, two of the three that abstain. Their
    candidates came out wrecked rather than marginal: a -39.7 dB hole at 40 Hz.
    """
    from beqforge.diagnose import diagnose
    from beqforge.pipeline import counterfactual_target

    params = PipelineParams()
    diagnosis = diagnose(walled)
    if not diagnosis.filtered_channels:
        pytest.skip("fixture shows no knee, so there is nothing to restore")
    target = counterfactual_target(walled, diagnosis, 25.0, params)
    live = np.flatnonzero(target > 1e-9)
    assert live.size, "the fixture's LFE is high-passed; there should be a deficit"
    # the old rule put the last live point exactly at the share band's top edge
    assert DESIGN_GRID[live[-1]] != pytest.approx(35.0, rel=0.02)
    # tapered rather than cut: no single-point step at the top of the correction
    steps = np.abs(np.diff(target[: live[-1] + 1]))
    assert steps.max() < 1.0, (
        f"a step of {steps.max():.2f} dB is a cliff the fitter must chase"
    )


def test_proposals_carry_their_own_notes_and_not_the_runs(walled) -> None:
    """C2: a run's limitations are reported once, on the report.

    Every proposal used to carry all of them too, so a candidate's printed notes, its `.beq`
    export and the ledger each repeated the run's limitations once per candidate.
    """
    from beqforge.pipeline import analyse, propose

    params = PipelineParams(strategies=("flatten",))
    analysed = analyse(walled, params)
    assert analysed.limitations, "the run should report its limitations somewhere"
    for proposal in propose(walled, analysed):
        assert not set(proposal.notes) & set(analysed.limitations), proposal.label


def test_a_reference_above_the_sub_band_is_no_reference(walled) -> None:
    """A mix whose only flat region starts above the sub-feed low-pass has no bass passband.

    Dossier 137: the centre carries 74% of a plateau at 143-200 Hz and the LFE is 98% digital
    silence. Measured against that plateau the whole sub band reads as a deficit, and the run
    declined only because the judged band collapsed to 0.12 octaves — the right answer for a
    wrong reason. The reason is that the band a BEQ acts on has nothing to restore towards.

    What the sub band holds there is low-level material unrelated to the programme, so the
    fixture carries some: a noiseless stopband tracks the programme perfectly, which is
    leakage the tracking test cannot tell from content, and not what Dossier looks like.
    """
    from scipy import signal

    from beqforge.pipeline import analyse

    samples = int(FS * 300.0)
    unrelated = signal.sosfilt(
        signal.butter(8, 80.0, btype="low", fs=FS, output="sos"),
        scened_noise(31, samples),
    )
    dialogue_led = material_from(
        {"C": high_passed(scened_noise(23, samples), 120.0, order=8) + 0.3 * unrelated}
    )
    params = PipelineParams(strategies=("flatten",))
    analysed = analyse(dialogue_led, params)
    assert analysed.mix_plateau_hz[0] >= 80.0, analysed.mix_plateau_hz
    assert analysed.diagnosis.noise_floor_hz >= 80.0, analysed.diagnosis.noise_floor_hz
    assert any("in the band the sub plays" in b for b in analysed.blockers)

    assert not any(
        "in the band the sub plays" in b for b in analyse(walled, params).blockers
    )


def test_a_reference_above_the_sub_band_still_restores_content_that_tracks() -> None:
    """A filter can slope a bass passband away until the only flat region is above the sub.

    Black Bag with LR4 @ 30 injected: its 50-83 Hz plateau became a slope, the only flat
    region left started above 80 Hz, and the sub-band blocker declined — although the mix
    still tracks the programme down to 9 Hz. That low end is content to restore.
    """
    from beqforge.pipeline import analyse

    samples = int(FS * 300.0)
    sloped = material_from(
        {"C": high_passed(scened_noise(23, samples), 120.0, order=2)}
    )
    analysed = analyse(sloped, PipelineParams(strategies=("flatten",)))
    assert analysed.mix_plateau_hz[0] >= 80.0, analysed.mix_plateau_hz
    # NaN: every band tracked, which must count as content, not as nothing tracking
    assert not analysed.diagnosis.noise_floor_hz >= 80.0
    assert not any("in the band the sub plays" in b for b in analysed.blockers)


def test_an_infrasonic_plateau_is_no_reference(walled) -> None:
    """Beneath a plateau starting within an octave of the judging floor there is nothing to
    restore (TODO 29, O2).

    Don't Bother to Knock and Ace in the Hole found their plateau at 4.0-10.8 Hz, rumble under
    a programme that sits far higher; shortfall and ripple measured against it mean nothing.
    """
    from scipy import signal

    from beqforge.pipeline import analyse

    samples = int(FS * 300.0)
    rumble = signal.sosfilt(
        signal.butter(8, 11.0, btype="low", fs=FS, output="sos"),
        scened_noise(31, samples),
    )
    rumbling = material_from(
        {"C": high_passed(scened_noise(23, samples), 60.0, order=4) + rumble}
    )
    params = PipelineParams(strategies=("flatten",))
    analysed = analyse(rumbling, params)
    assert analysed.mix_plateau_hz[0] < 10.0, analysed.mix_plateau_hz
    assert any("no low end beneath it to restore" in b for b in analysed.blockers)

    assert not any(
        "no low end beneath it to restore" in b
        for b in analyse(walled, params).blockers
    )


def test_a_passband_whose_knee_lands_under_the_line_is_a_reference() -> None:
    """A plateau starting just under 10 Hz that runs on up the band, over a real rolloff, is
    the bass passband and the rolloff is what to restore (TODO 31).

    A Quiet Place: Day One (9.9-44.2 Hz), Elysium (9.3-54.8) and Pan (10.0-43.8) all have
    catalogue BEQs restoring the band beneath, and O2 refused them.
    """
    from beqforge.pipeline import analyse

    samples = int(FS * 300.0)
    kneed = material_from({"C": high_passed(scened_noise(23, samples), 9.0, order=12)})
    analysed = analyse(kneed, PipelineParams(strategies=("flatten",)))
    low, high = analysed.mix_plateau_hz
    assert low < 10.0 and high >= 20.0, analysed.mix_plateau_hz
    assert not analysed.blockers, analysed.blockers


@pytest.fixture(scope="module")
def steep_into_noise():
    """A 12th-order high-pass at 30 Hz, then a stationary floor 60 dB down — the shape of the
    noise-floored steep injections (TODO.md, steep-filter policy)."""
    samples = int(FS * 300.0)
    programme = high_passed(scened_noise(23, samples), 30.0, order=12)
    floor = (
        1e-3
        * np.std(programme)
        * np.random.default_rng(5).standard_normal(programme.size)
    )
    return material_from({"L": programme + floor})


def test_the_content_edge_is_opt_in(steep_into_noise) -> None:
    """Off by default: the judged band is the tracking floor's, exactly as before.

    On, it starts where contrast stops licensing the deficit — above the tracking floor on
    a steep filter falling into a noise floor, and still below the filter's corner.
    """
    from beqforge.pipeline import analyse

    default = analyse(steep_into_noise, PipelineParams(strategies=("flatten",)))
    floor = default.diagnosis.noise_floor_hz
    assert default.judged_band_hz[0] == pytest.approx(max(floor, 5.0))

    opted = analyse(
        steep_into_noise,
        PipelineParams(strategies=("flatten",), judge_from_content_edge=True),
    )
    low, high = opted.judged_band_hz
    assert floor < low < 30.0, (floor, low)
    assert high >= low * 2.0 ** PipelineParams().accept.min_judge_octaves - 1e-9


def test_the_content_edge_leaves_a_fully_licensed_band_alone(walled) -> None:
    """Where contrast licenses the deficit all the way down, the band's own edge stands —
    not the grid bin above it, which moved every real title's band by one bin."""
    from beqforge.pipeline import analyse

    default = analyse(walled, PipelineParams(strategies=("flatten",)))
    opted = analyse(
        walled, PipelineParams(strategies=("flatten",), judge_from_content_edge=True)
    )
    assert opted.judged_band_hz == default.judged_band_hz


def test_below_the_judged_band_a_cascade_may_not_outboost_contrast() -> None:
    """The guard that stands in for the shape clauses below the content edge.

    Judged from the bottom of the design range: under it the ceiling reads zero only because
    nothing was measured, and judging there rejected sound candidates on "boosts 0.2 Hz".
    """
    from types import SimpleNamespace

    from beqforge.accept import Verdict
    from beqforge.pipeline import _within_ceiling

    params = PipelineParams()
    freqs = np.geomspace(0.2, 100.0, 400)
    before = np.zeros_like(freqs)
    ceiling = np.where(DESIGN_GRID < 20.0, 2.0, 40.0)
    passing = Verdict(True, [], [], 0.0, 0.0, 5.0, 0.0)

    def judged(boost_below_edge: float):
        after = np.where(freqs < 20.0, boost_below_edge, 10.0)
        correction = SimpleNamespace(
            freqs=freqs, before_db=before, after_db=after, band_hz=(20.0, 40.0)
        )
        return _within_ceiling(passing, correction, ceiling, params)

    assert judged(2.0 + params.accept.level_tolerance_db - 0.1).passed
    lifted = judged(12.0)
    assert not lifted.passed
    assert "lifting the quiet floor" in lifted.failures[-1]
    assert float(lifted.failures[-1].split(" Hz")[0].split()[-1]) >= 5.0


def test_the_goal_tilt_shapes_what_every_target_is_measured_against(walled) -> None:
    """The preference dial generates: a rise asks for more below the knee, a rolloff less.

    It used to be acceptance-only — asking for a rise discarded flat candidates rather than
    producing rising ones.
    """
    import dataclasses

    from beqforge.pipeline import _flat_deficit, _judged_top_hz, low_end_deficit_db

    def asked(tilt: float) -> np.ndarray:
        accept = dataclasses.replace(
            PipelineParams().accept, target_tilt_db_per_octave=tilt
        )
        return low_end_deficit_db(walled, PipelineParams(accept=accept))

    flat, rise, rolloff = asked(0.0), asked(2.0), asked(-2.0)
    pivot = _judged_top_hz(
        _flat_deficit(walled, PipelineParams())[-1], PipelineParams()
    )
    well_below = DESIGN_GRID < pivot / 4  # two octaves under the pivot: +/-4 dB of goal
    assert np.all(rise[well_below] >= flat[well_below] + 3.0)
    assert np.all(rolloff[well_below] <= flat[well_below])
    assert np.array_equal(asked(0.0), flat)


def test_a_low_end_within_the_goal_tolerance_is_left_alone(walled) -> None:
    """The tolerance dial replaced an unstated 1 dB minimum, and says why it abstained."""
    import dataclasses

    from beqforge.designer import _decline_for_blockers

    lenient = dataclasses.replace(PipelineParams().accept, goal_tolerance_db=100.0)
    report = run(walled, PipelineParams(strategies=("flatten",), accept=lenient))
    assert report.accepted is None and not report.candidates
    assert report.blockers and "nothing worth correcting" in report.blockers[0]
    assert _decline_for_blockers(report.blockers)[0] == "within_goal_tolerance"


class _Judged:
    def __init__(self, passed: bool):
        self.passed = passed
        self.failures = [] if passed else ["tilts +3.0 dB/oct where +0.0 was intended"]
        self.margins = {"tilt": 1.0 if passed else 3.0}


def _choosing(passes: set[int]):
    """A judge that passes the cascades of these lengths, logging what it was asked."""
    import dataclasses

    from beqforge.pipeline import Candidate

    asked: list[tuple[int, bool]] = []

    def judge(filters, error, measured):
        asked.append((len(filters), measured))
        stand_in = object.__new__(Candidate)
        fields = {f.name: None for f in dataclasses.fields(Candidate)}
        fields.update(
            filters=filters,
            target_notes=(),
            verdict=_Judged(len(filters) in passes),
            # a band off the design grid, so no lift is computed from these stand-in filters
            correction=SimpleNamespace(band_hz=(1e6, 2e6)),
        )
        for name, value in fields.items():
            object.__setattr__(stand_in, name, value)
        return stand_in

    return judge, asked


def test_the_first_near_equal_fit_the_judge_passes_is_kept() -> None:
    """TODO 32: the fitter's four-section answer fails, an equal two-section fit passes."""
    from beqforge.pipeline import _choose_fit

    two, four = [object()] * 2, [object()] * 4
    judge, asked = _choosing({2})
    kept = _choose_fit((four, 2.64), [(two, 2.64), (four, 2.64)], judge, lambda c: True)
    assert kept.filters is two
    assert asked == [(2, False), (2, True)]  # only the one kept is measured in full
    assert "4-section answer" in kept.target_notes[-1]


def test_with_nothing_passing_the_fitters_answer_is_reported() -> None:
    from beqforge.pipeline import _choose_fit

    two, four = [object()] * 2, [object()] * 4
    judge, asked = _choosing(set())
    kept = _choose_fit((four, 2.64), [(two, 2.64), (four, 2.64)], judge, lambda c: True)
    assert kept.filters is four
    assert asked[-1] == (4, True)
    assert kept.target_notes == ()


def test_a_lone_fit_is_judged_once() -> None:
    from beqforge.pipeline import _choose_fit

    four = [object()] * 4
    judge, asked = _choosing({4})
    kept = _choose_fit((four, 2.64), [(four, 2.64)], judge, lambda c: True)
    assert kept.filters is four
    assert asked == [(4, True)]


def test_an_alternative_lifting_within_the_goal_tolerance_is_not_kept() -> None:
    """A search over fits must not find a design the goal calls not worth making."""
    from beqforge.pipeline import _choose_fit

    one, three = [object()], [object()] * 3
    judge, _ = _choosing({1})
    options = [(one, 1.17), (three, 0.94)]
    kept = _choose_fit((three, 0.94), options, judge, lambda c: False)
    assert kept.filters is three


def test_every_fit_chosen_among_is_recorded_with_what_it_scored() -> None:
    """TODO 34: a threshold change is scored from these, which fit it would keep included."""
    from beqforge.pipeline import _choose_fit

    two, three, four = [object()] * 2, [object()] * 3, [object()] * 4
    judge, _ = _choosing({3})
    kept = _choose_fit(
        (four, 2.6), [(two, 2.5), (three, 2.6), (four, 2.6)], judge, lambda c: True
    )
    assert [(o["sections"], o["kept"], o.get("passed")) for o in kept.fit_options] == [
        (2, False, False),
        (3, True, True),
        (4, False, None),  # never judged: the one before it was kept
    ]
    assert kept.fit_options[0]["margins"] == {"tilt": 3.0}
    assert kept.fit_options[2]["answer"] and "margins" not in kept.fit_options[2]

    judge, _ = _choosing(set())
    declined = _choose_fit(
        (four, 2.6), [(two, 2.5), (four, 2.6)], judge, lambda c: True
    )
    assert [(o["sections"], o["kept"]) for o in declined.fit_options] == [
        (2, False),
        (4, True),  # none passes: the fitter's answer is what is reported
    ]


def test_the_judged_band_stops_at_the_bass_ceiling_but_keeps_its_octave() -> None:
    """TODO 39: the deficit's end is capped at the ceiling; the one-octave span is not, since
    a slope read over less is arbitrary (`AcceptParams.min_judge_octaves`)."""
    from beqforge.pipeline import _judged_top_hz

    params = PipelineParams()
    assert _judged_top_hz(190.0, params, 22.0) == 60.0
    assert _judged_top_hz(190.0, params, 22.0, ceiling=False) == 190.0
    assert _judged_top_hz(35.0, params, 10.0) == 35.0
    assert _judged_top_hz(190.0, params, 50.0) == 100.0


def _ranked(*candidates: tuple[str, int, float]) -> str | None:
    """`Report.accepted` over passing stand-ins: (label, sections, departure dB)."""
    from beqforge.pipeline import Report

    report = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                label=label,
                filters=[None] * sections,
                verdict=SimpleNamespace(passed=True),
                correction=SimpleNamespace(departure_db=lambda _tilt, d=departure: d),
            )
            for label, sections, departure in candidates
        ],
        accept=PipelineParams().accept,
        ranking_tie_db=0.25,
    )
    chosen = Report.accepted.fget(report)
    return None if chosen is None else chosen.label


def test_a_flatness_tie_goes_to_the_strategy_listed_first() -> None:
    """TODO 32: a near-equal fit's section count re-rolls with the arithmetic, so a tie went
    one way or the other on the last digits. The registry's order does not move."""
    assert next(iter(STRATEGIES)) == "flatten"
    for order in (
        [("parametric", 1, 1.20), ("flatten", 2, 1.28)],
        [("flatten", 2, 1.28), ("parametric", 1, 1.20)],
    ):
        assert _ranked(*order) == "flatten"
    # depths of one strategy keep the order they were proposed in
    assert (
        _ranked(
            ("counterfactual/25dB", 3, 4.9),
            ("counterfactual/35dB", 1, 4.8),
            ("parametric", 1, 4.7),
        )
        == "counterfactual/25dB"
    )


def test_outside_the_tie_the_flatter_candidate_wins_whatever_its_strategy() -> None:
    assert _ranked(("flatten", 1, 1.6), ("parametric", 3, 1.2)) == "parametric"
