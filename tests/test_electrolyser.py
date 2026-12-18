"""Tests of the Electrolyser component: exergy balance by form and its cost equations."""

import logging

import numpy as np
import pytest

from exerpy.components.electrochemistry.electrolyser import Electrolyser

# m, e_T, e_M, e_CH of a solid oxide cell: steam with some hydrogen and sweep air in, hydrogen-rich gas and
# oxygen-enriched air out. Over all streams the thermal exergy falls, the mechanical and chemical exergy rise.
STREAMS = {
    "cathode_in": (10.0, 1500.0, 6.0, 2000.0),
    "air_in": (17.0, 480.0, 30.0, 10.0),
    "cathode_out": (2.0, 3700.0, 240.0, 60000.0),
    "anode_out": (25.0, 440.0, 30.0, 200.0),
}
POWER = 130000.0
# By hand: dT = 18400 - 23160 = -4760, dM = 1230 - 570 = 660, dCH = 125000 - 20170 = 104830, dPH = 19630 - 23730
D_T, D_M, D_CH, D_PH = -4760.0, 660.0, 104830.0, -4100.0


def stream(name, chemical=True):
    m, e_T, e_M, e_CH = STREAMS[name]
    conn = {"name": name, "kind": "material", "m": m, "e_T": e_T, "e_M": e_M, "e_PH": e_T + e_M}
    conn.update({"E_T": m * e_T, "E_M": m * e_M, "E_PH": m * (e_T + e_M)})
    if chemical:
        conn.update({"e_CH": e_CH, "E_CH": m * e_CH})
    return conn


def electrolyser(chemical=True, heat=None):
    el = Electrolyser(name="EL")
    el.inl = {
        0: stream("cathode_in", chemical),
        1: stream("air_in", chemical),
        2: {"name": "power", "kind": "power", "E": POWER},
    }
    el.outl = {0: stream("cathode_out", chemical), 1: stream("anode_out", chemical)}
    if heat is not None:
        el.outl[2] = {"name": "heat", "kind": "heat", "E": heat}
    return el


@pytest.mark.parametrize(
    "split, E_F, E_P",
    [(True, POWER - D_T, D_M + D_CH), (False, POWER - D_PH, D_CH)],
    ids=["split", "no_split"],
)
def test_fuel_and_product_by_exergy_form(split, E_F, E_P):
    """A form that rises over all streams is product, one that falls is fuel, with the power."""
    el = electrolyser()
    el.calc_exergy_balance(T0=288.15, p0=101325, split_physical_exergy=split)

    assert pytest.approx(E_F) == el.E_F
    assert pytest.approx(E_P) == el.E_P
    assert pytest.approx(E_F - E_P) == el.E_D
    assert el.epsilon == pytest.approx(E_P / E_F)
    assert el.product_forms == (["M", "CH"] if split else ["CH"])


def test_heat_given_off_is_product():
    el = electrolyser(heat=500.0)
    el.calc_exergy_balance(T0=288.15, p0=101325, split_physical_exergy=True)
    assert pytest.approx(D_M + D_CH + 500.0) == el.E_P


def test_without_chemical_exergy_warns(caplog):
    el = electrolyser(chemical=False)
    with caplog.at_level(logging.WARNING):
        el.calc_exergy_balance(T0=288.15, p0=101325, split_physical_exergy=True)
    assert "misses the hydrogen formed" in caplog.text
    assert pytest.approx(D_M) == el.E_P


def test_missing_material_streams_raise():
    el = Electrolyser(name="EL")
    el.inl = {0: {"name": "power", "kind": "power", "E": POWER}}
    el.outl = {0: stream("cathode_out")}
    with pytest.raises(ValueError, match="at least one material inlet and outlet"):
        el.calc_exergy_balance(T0=288.15, p0=101325, split_physical_exergy=True)


def solve_costs(el, c_in, c_power, Z):
    """
    Solve the cost balance, the auxiliary equations and the boundary rows of a single electrolyser.

    The inlets enter at the specific cost ``c_in`` per exergy form and the power at ``c_power``.
    """
    labels = ("T", "M", "CH")
    streams = [*el.inl.values(), *el.outl.values()]
    col = 0
    for s in streams:
        if s["kind"] == "material":
            s["CostVar_index"] = {label: col + i for i, label in enumerate(labels)}
            col += len(labels)
        else:
            s["CostVar_index"] = {"exergy": col}
            col += 1
    A, b, row = np.zeros((col, col)), np.zeros(col), 0
    for s in el.inl.values():
        for label, idx in s["CostVar_index"].items():
            A[row, idx] = 1
            b[row] = c_power * s["E"] if label == "exergy" else c_in * s[f"E_{label}"]
            row += 1
    for s in el.inl.values():
        for idx in s["CostVar_index"].values():
            A[row, idx] = 1
    for s in el.outl.values():
        for idx in s["CostVar_index"].values():
            A[row, idx] = -1
    b[row] = -Z
    row += 1
    A, b, row, equations = el.aux_eqs(A, b, row, 288.15, {}, True, True)
    assert row == col
    C = np.linalg.solve(A, b)
    for s in streams:
        for label, idx in s["CostVar_index"].items():
            s["C_TOT" if label == "exergy" else f"C_{label}"] = C[idx]
    return equations


@pytest.mark.parametrize("heat", [None, 500.0], ids=["no_heat", "heat_given_off"])
def test_cost_rules(heat):
    """F-rule for the thermal exergy, one specific cost for each product form and for the heat, closed balance."""
    el = electrolyser(heat=heat)
    el.calc_exergy_balance(T0=288.15, p0=101325, split_physical_exergy=True)
    c_in, c_power, Z = 2e-9, 20e-9, 0.05
    equations = solve_costs(el, c_in, c_power, Z)

    cathode, anode = el.outl[0], el.outl[1]
    # The thermal exergy falls: both outlets keep the average specific cost of the inlets.
    for out in (cathode, anode):
        assert out["C_T"] / out["E_T"] == pytest.approx(c_in)
    # The rising forms: one specific cost per form at the outlets, one per unit of rise across forms.
    for form in ("M", "CH"):
        assert cathode[f"C_{form}"] / cathode[f"E_{form}"] == pytest.approx(anode[f"C_{form}"] / anode[f"E_{form}"])
    rise = {form: el._cost_change(form) / el._change(form) for form in ("M", "CH")}
    assert rise["M"] == pytest.approx(rise["CH"])
    if heat is not None:
        assert el.outl[2]["C_TOT"] / heat == pytest.approx(rise["M"])
    assert {eq["kind"] for eq in equations.values()} == {"aux_f_rule", "aux_p_rule"}

    el.Z_costs = Z
    el.exergoeconomic_balance(T0=288.15, chemical_exergy_enabled=True, split_physical_exergy=True)
    assert pytest.approx(el.C_F + Z) == el.C_P
    assert el.c_P == pytest.approx(rise["M"])


def test_heat_exchange_warns(caplog):
    """An electrolyser that gives off heat besides its power warns, a stack without heat does not."""
    electrolyser().calc_exergy_balance(298.15, 101325, split_physical_exergy=True)
    assert "exchanges heat" not in caplog.text
    electrolyser(heat=5000.0).calc_exergy_balance(298.15, 101325, split_physical_exergy=True)
    assert "exchanges heat besides its electric power" in caplog.text
