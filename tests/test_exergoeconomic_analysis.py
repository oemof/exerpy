"""
Unit and integration tests for the ExergoeconomicAnalysis class.

This file contains tests that verify the exergoeconomic analysis workflow,
including cost variable initialization, cost assignment, matrix construction,
solving, results generation, and evaluation.
"""

import json
import logging
import os
import re
from types import SimpleNamespace

import CoolProp.CoolProp as CP
import numpy as np
import pandas as pd
import pytest

from exerpy.analyses import ExergoeconomicAnalysis
from exerpy.analyses import ExergyAnalysis
from exerpy.components.component import Component
from exerpy.components.component import component_registry
from exerpy.components.helpers.cycle_closer import CycleCloser
from exerpy.components.nodes.deaerator import Deaerator
from exerpy.components.nodes.mixer import Mixer

# =============================================================================
# Mock Components with Exergoeconomic Methods
# =============================================================================


@component_registry
class MockExergoTurbine(Component):
    """Mock turbine for exergoeconomic testing (Case 1: both T > T0)."""

    def calc_exergy_balance(self, T0, p0, split_physical_exergy=True):
        # Sum power from outlet power connections
        total_power = sum(conn.get("energy_flow", 0) for conn in self.outl.values() if conn.get("kind") == "power")
        self.P = total_power
        self.E_P = self.P
        # E_F = PH_in - PH_out (material streams only)
        mat_outl_ePH = sum(o["m"] * o["e_PH"] for o in self.outl.values() if o.get("kind") == "material")
        self.E_F = self.inl[0]["m"] * self.inl[0]["e_PH"] - mat_outl_ePH
        self.E_D = self.E_F - self.E_P
        self.epsilon = self.calc_epsilon()

    def aux_eqs(self, A, b, counter, T0, equations, chemical_exergy_enabled, split_physical_exergy=True):
        """F-principle: c_T_in = c_T_out, c_M_in = c_M_out."""
        inlet = self.inl[0]
        outlet = self.outl[0]
        # Only material outlets
        material_outlets = [o for o in self.outl.values() if o.get("kind") == "material"]
        for outlet in material_outlets:
            # Thermal: 1/E_T_in * C_T_in - 1/E_T_out * C_T_out = 0
            A[counter, inlet["CostVar_index"]["T"]] = 1 / inlet["E_T"] if inlet["e_T"] != 0 else 1
            A[counter, outlet["CostVar_index"]["T"]] = -1 / outlet["E_T"] if outlet["e_T"] != 0 else -1
            equations[counter] = {"kind": "aux_f_rule", "objects": [self.name], "property": "c_T"}
            b[counter] = 0

            # Mechanical: 1/E_M_in * C_M_in - 1/E_M_out * C_M_out = 0
            A[counter + 1, inlet["CostVar_index"]["M"]] = 1 / inlet["E_M"] if inlet["e_M"] != 0 else 1
            A[counter + 1, outlet["CostVar_index"]["M"]] = -1 / outlet["E_M"] if outlet["e_M"] != 0 else -1
            equations[counter + 1] = {"kind": "aux_f_rule", "objects": [self.name], "property": "c_M"}
            b[counter + 1] = 0
            counter += 2
        return A, b, counter, equations

    def exergoeconomic_balance(self, T0, chemical_exergy_enabled=False, split_physical_exergy=True):
        """Case 1: T_in, T_out >= T0. Product = power, Fuel = PH_in - PH_out."""
        C_power_out = sum(s.get("C_TOT", 0) for s in self.outl.values() if s.get("kind") == "power")
        material_outlets = [o for o in self.outl.values() if o.get("kind") == "material"]
        sum_C_PH_out = sum(o.get("C_PH", 0) for o in material_outlets)

        self.C_P = C_power_out
        self.C_F = self.inl[0].get("C_PH", 0) - sum_C_PH_out
        self.c_F = self.C_F / self.E_F if self.E_F != 0 else 0
        self.c_P = self.C_P / self.E_P if self.E_P != 0 else 0
        self.C_D = self.c_F * self.E_D
        self.r = (self.C_P - self.C_F) / self.C_F if self.C_F != 0 else 0
        self.f = self.Z_costs / (self.Z_costs + self.C_D) if (self.Z_costs + self.C_D) != 0 else 0


@component_registry
class MockExergoCompressor(Component):
    """Mock compressor for exergoeconomic testing (Case 1: both T > T0)."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.Z_costs = kwargs.get("Z_costs", 0.0)

    def calc_exergy_balance(self, T0, p0, split_physical_exergy=True):
        # Power input
        power_conn = None
        for conn in self.inl.values():
            if conn.get("kind") == "power":
                power_conn = conn
                break
        self.P = power_conn["energy_flow"] if power_conn else 0
        self.E_F = abs(self.P)
        self.E_P = self.outl[0]["m"] * (self.outl[0]["e_PH"] - self.inl[0]["e_PH"])
        self.E_D = self.E_F - self.E_P
        self.epsilon = self.calc_epsilon()

    def aux_eqs(self, A, b, counter, T0, equations, chemical_exergy_enabled, split_physical_exergy=True):
        """P-principle for Case 1: (c_T_out - c_T_in)/dET = (c_M_out - c_M_in)/dEM."""
        inlet = self.inl[0]
        outlet = self.outl[0]
        dET = outlet["E_T"] - inlet["E_T"]
        dEM = outlet["E_M"] - inlet["E_M"]
        if dET != 0 and dEM != 0:
            A[counter, inlet["CostVar_index"]["T"]] = -1 / dET
            A[counter, outlet["CostVar_index"]["T"]] = 1 / dET
            A[counter, inlet["CostVar_index"]["M"]] = 1 / dEM
            A[counter, outlet["CostVar_index"]["M"]] = -1 / dEM
            equations[counter] = {"kind": "aux_p_rule", "objects": [self.name], "property": "c_T, c_M"}
        b[counter] = 0
        counter += 1
        return A, b, counter, equations

    def exergoeconomic_balance(self, T0, chemical_exergy_enabled=False, split_physical_exergy=True):
        """Case 1: T_in, T_out >= T0. Product = PH_out - PH_in, Fuel = power."""
        power_cost = 0
        for stream in self.inl.values():
            if stream.get("kind") == "power":
                power_cost = stream.get("C_TOT", 0)
                break
        self.C_P = self.outl[0].get("C_PH", 0) - self.inl[0].get("C_PH", 0)
        self.C_F = power_cost
        self.c_F = self.C_F / self.E_F if self.E_F != 0 else 0
        self.c_P = self.C_P / self.E_P if self.E_P != 0 else 0
        self.C_D = self.c_F * self.E_D
        self.r = (self.C_P - self.C_F) / self.C_F if self.C_F != 0 else 0
        self.f = self.Z_costs / (self.Z_costs + self.C_D) if (self.Z_costs + self.C_D) != 0 else 0


# =============================================================================
# Fixtures
# =============================================================================

# System layout:
#   [ambient air] --conn "1"--> [Compressor C1] --conn "2"--> [Turbine T1] --conn "3"--> [exhaust]
#   [power in]    --conn "P_in"--> [Compressor C1]
#   [Turbine T1]  --conn "P_out"--> [power out]


@pytest.fixture
def mock_exergoecon_component_data():
    """Component data for exergoeconomic testing."""
    return {
        "MockExergoCompressor": {"C1": {"name": "C1", "type": "MockExergoCompressor", "type_index": 24, "eta_s": 0.85}},
        "MockExergoTurbine": {"T1": {"name": "T1", "type": "MockExergoTurbine", "type_index": 23, "eta_s": 0.9}},
    }


@pytest.fixture
def mock_exergoecon_connection_data():
    """Connection data with e_T, e_M, E_T, E_M fields for exergoeconomic analysis."""
    return {
        "1": {
            "kind": "material",
            "source_component": None,
            "source_connector": None,
            "target_component": "C1",
            "target_connector": 0,
            "T": 298.15,
            "p": 101325,
            "m": 100.0,
            "h": 300000,
            "s": 6800,
            "e_PH": 0.0,
            "e_T": 0.0,
            "e_M": 0.0,
            "E_PH": 0.0,
            "E_T": 0.0,
            "E_M": 0.0,
            "E": 0.0,
            "mass_composition": {"N2": 0.79, "O2": 0.21},
        },
        "2": {
            "kind": "material",
            "source_component": "C1",
            "source_connector": 0,
            "target_component": "T1",
            "target_connector": 0,
            "T": 600.0,
            "p": 1013250,
            "m": 100.0,
            "h": 610000,
            "s": 7100,
            "e_PH": 300.0,
            "e_T": 100.0,
            "e_M": 200.0,
            "E_PH": 30000.0,
            "E_T": 10000.0,
            "E_M": 20000.0,
            "E": 30000.0,
            "mass_composition": {"N2": 0.79, "O2": 0.21},
        },
        "3": {
            "kind": "material",
            "source_component": "T1",
            "source_connector": 0,
            "target_component": None,
            "target_connector": None,
            "T": 400.0,
            "p": 101325,
            "m": 100.0,
            "h": 400000,
            "s": 7200,
            "e_PH": 50.0,
            "e_T": 30.0,
            "e_M": 20.0,
            "E_PH": 5000.0,
            "E_T": 3000.0,
            "E_M": 2000.0,
            "E": 5000.0,
            "mass_composition": {"N2": 0.79, "O2": 0.21},
        },
        "P_in": {
            "kind": "power",
            "source_component": None,
            "source_connector": None,
            "target_component": "C1",
            "target_connector": 1,
            "energy_flow": 31000.0,
            "E": 31000.0,
        },
        "P_out": {
            "kind": "power",
            "source_component": "T1",
            "source_connector": 1,
            "target_component": None,
            "target_connector": None,
            "energy_flow": 21000.0,
            "E": 21000.0,
        },
    }


@pytest.fixture
def analyzed_exergy(mock_exergoecon_component_data, mock_exergoecon_connection_data):
    """Pre-analyzed ExergyAnalysis instance with split_physical_exergy=True."""
    ea = ExergyAnalysis(
        mock_exergoecon_component_data,
        mock_exergoecon_connection_data,
        298.15,
        101325,
        split_physical_exergy=True,
    )
    fuel = {"inputs": ["1", "P_in"], "outputs": []}
    product = {"inputs": ["P_out", "3"], "outputs": []}
    ea.analyse(fuel, product)
    return ea


@pytest.fixture
def exergoecon(analyzed_exergy):
    """ExergoeconomicAnalysis instance ready for testing."""
    return ExergoeconomicAnalysis(analyzed_exergy)


@pytest.fixture
def valid_costs():
    """Cost dictionary with all required Z and c values."""
    return {
        "C1_Z": 80.0,  # currency/h
        "T1_Z": 100.0,  # currency/h
        "1_c": 0.0,  # currency/GJ (free ambient air)
        "P_in_c": 5.0,  # currency/GJ (external power input cost)
    }


# =============================================================================
# Group A: __init__() Tests
# =============================================================================


class TestInit:
    def test_init_without_split_physical_exergy(self, mock_exergoecon_component_data, mock_exergoecon_connection_data):
        """A material stream carries a single physical cost variable when the split is off."""
        ea = ExergyAnalysis(
            mock_exergoecon_component_data,
            mock_exergoecon_connection_data,
            298.15,
            101325,
            split_physical_exergy=False,
        )
        ea.analyse({"inputs": ["1", "P_in"]}, {"inputs": ["P_out", "3"]})
        eco = ExergoeconomicAnalysis(ea)
        assert eco.split_physical_exergy is False
        assert eco.cost_labels == ("PH",)

    def test_init_succeeds_with_split_true(self, exergoecon, analyzed_exergy):
        """Attributes correctly set from ExergyAnalysis."""
        assert exergoecon.connections is analyzed_exergy.connections
        assert exergoecon.components is analyzed_exergy.components
        assert exergoecon.Tamb == 298.15
        assert exergoecon.pamb == 101325
        assert exergoecon.E_F_dict is analyzed_exergy.E_F_dict
        assert exergoecon.E_P_dict is analyzed_exergy.E_P_dict

    def test_init_default_currency_eur(self, exergoecon):
        """Default currency is EUR."""
        assert exergoecon.currency == "EUR"

    def test_init_custom_currency(self, analyzed_exergy):
        """Custom currency stored."""
        eco = ExergoeconomicAnalysis(analyzed_exergy, currency="USD")
        assert eco.currency == "USD"

    def test_init_empty_state(self, exergoecon):
        """Initial state has zero variables and empty dicts."""
        assert exergoecon.num_variables == 0
        assert exergoecon.variables == {}
        assert exergoecon.equations == {}


# =============================================================================
# Group B: initialize_cost_variables() Tests
# =============================================================================


class TestInitializeCostVariables:
    def test_initialize_material_stream_indices(self, exergoecon):
        """Material streams get T and M indices (2 per stream without chem exergy)."""
        exergoecon.initialize_cost_variables()
        for name, conn in exergoecon.connections.items():
            if conn.get("kind") == "material" and "CostVar_index" in conn:
                assert "T" in conn["CostVar_index"]
                assert "M" in conn["CostVar_index"]

    def test_initialize_power_connection_index(self, exergoecon):
        """Power connections get 1 'exergy' index."""
        exergoecon.initialize_cost_variables()
        for name, conn in exergoecon.connections.items():
            if conn.get("kind") == "power" and "CostVar_index" in conn:
                assert "exergy" in conn["CostVar_index"]
                assert len(conn["CostVar_index"]) == 1

    def test_initialize_total_variable_count(self, exergoecon):
        """num_variables matches expected count: 3 material * 2 + 2 power * 1 = 8."""
        exergoecon.initialize_cost_variables()
        assert exergoecon.num_variables == 8

    def test_initialize_variables_dict(self, exergoecon):
        """Variables dict maps indices to correct names."""
        exergoecon.initialize_cost_variables()
        var_names = list(exergoecon.variables.values())
        # Check that variable names follow the pattern C_{name}_T, C_{name}_M, C_{name}_TOT
        assert any("_T" in v for v in var_names)
        assert any("_M" in v for v in var_names)
        assert any("_TOT" in v for v in var_names)

    def test_initialize_with_chemical_exergy(self, mock_exergoecon_component_data, mock_exergoecon_connection_data):
        """With chemical exergy, material streams get 3 indices (T, M, CH)."""
        # Add e_CH to material connections
        for name, conn in mock_exergoecon_connection_data.items():
            if conn.get("kind") == "material":
                conn["e_CH"] = 50.0
                conn["E_CH"] = conn["m"] * conn["e_CH"]
        ea = ExergyAnalysis(
            mock_exergoecon_component_data,
            mock_exergoecon_connection_data,
            298.15,
            101325,
            chemExLib="Ahrendts",
            split_physical_exergy=True,
        )
        ea.analyse({"inputs": ["1", "P_in"]}, {"inputs": ["P_out", "3"]})
        eco = ExergoeconomicAnalysis(ea)
        eco.initialize_cost_variables()
        # 3 material streams * 3 (T, M, CH) + 2 power * 1 = 11
        assert eco.num_variables == 11
        for name, conn in eco.connections.items():
            if conn.get("kind") == "material" and "CostVar_index" in conn:
                assert "CH" in conn["CostVar_index"]


# =============================================================================
# Group C: assign_user_costs() Tests
# =============================================================================


class TestAssignUserCosts:
    def test_assign_component_z_costs_conversion(self, exergoecon, valid_costs):
        """Z cost converted from currency/h to currency/s (÷3600)."""
        exergoecon.initialize_cost_variables()
        exergoecon.assign_user_costs(valid_costs)
        comp_c1 = exergoecon.components["C1"]
        assert comp_c1.Z_costs == pytest.approx(80.0 / 3600)

    def test_assign_missing_component_cost_raises(self, exergoecon):
        """ValueError for missing component Z cost."""
        exergoecon.initialize_cost_variables()
        incomplete_costs = {"1_c": 0.0}  # Missing C1_Z and T1_Z
        with pytest.raises(ValueError, match="mandatory but not provided"):
            exergoecon.assign_user_costs(incomplete_costs)

    def test_assign_input_material_cost(self, exergoecon, valid_costs):
        """c_TOT, C_TOT, c_T, C_T, c_M, C_M correctly computed."""
        exergoecon.initialize_cost_variables()
        exergoecon.assign_user_costs(valid_costs)
        conn1 = exergoecon.connections["1"]
        # 1_c = 0.0, so all costs should be 0
        assert conn1["c_TOT"] == pytest.approx(0.0)
        assert conn1["C_TOT"] == pytest.approx(0.0)

    def test_assign_missing_input_cost_raises(self, exergoecon):
        """ValueError for missing input connection cost."""
        exergoecon.initialize_cost_variables()
        costs_no_conn = {"C1_Z": 80.0, "T1_Z": 100.0}  # Missing 1_c
        with pytest.raises(ValueError, match="mandatory but not provided"):
            exergoecon.assign_user_costs(costs_no_conn)

    def test_assign_power_input_no_cost_required(self, exergoecon):
        """Power input without cost doesn't raise (but system may be underdetermined)."""
        exergoecon.initialize_cost_variables()
        # Costs without P_in_c — code doesn't raise for missing power input costs
        costs_no_power = {"C1_Z": 80.0, "T1_Z": 100.0, "1_c": 0.0}
        exergoecon.assign_user_costs(costs_no_power)  # Should not raise

    def test_assign_zero_cost_input(self, exergoecon, valid_costs):
        """Zero cost (free ambient air) works correctly."""
        exergoecon.initialize_cost_variables()
        exergoecon.assign_user_costs(valid_costs)
        conn1 = exergoecon.connections["1"]
        assert conn1["c_TOT"] == 0.0
        assert conn1["C_TOT"] == 0.0
        assert conn1.get("c_T", 0) == 0.0
        assert conn1.get("c_M", 0) == 0.0

    def test_assign_nonzero_input_cost(self, exergoecon):
        """Non-zero input cost distributes correctly."""
        exergoecon.initialize_cost_variables()
        costs = {"C1_Z": 80.0, "T1_Z": 100.0, "1_c": 10.0, "P_in_c": 5.0}  # 10 currency/GJ
        exergoecon.assign_user_costs(costs)
        conn1 = exergoecon.connections["1"]
        expected_c_TOT = 10.0 * 1e-9
        assert conn1["c_TOT"] == pytest.approx(expected_c_TOT)
        assert conn1["C_TOT"] == pytest.approx(expected_c_TOT * conn1["E"])


def _run_flash_tank(costs, split=True, e_CH=50000.0):
    """Cost a flash tank whose streams carry chemical exergy, unless ``e_CH`` is None."""
    streams = _flash_tank_connections()
    if e_CH is not None:
        for stream in streams.values():
            stream.update(e_CH=e_CH, E_CH=stream["m"] * e_CH, E=stream["E_PH"] + stream["m"] * e_CH)
    return _run_single_component(
        "FlashTank",
        streams,
        {"FT_Z": 12.0, **costs},
        split,
        E_F={"inputs": ["in"], "outputs": []},
        E_P={"inputs": ["vap", "liq"], "outputs": []},
    )


class TestCostPerExergyForm:
    """An entering material stream may have a known cost for each of its exergy forms."""

    @pytest.mark.parametrize(
        ("split", "costs", "expected"),
        [
            (True, {"in_c_T": 4.0, "in_c_M": 6.0, "in_c_CH": 8.0}, {"T": 4.0, "M": 6.0, "CH": 8.0}),
            (True, {"in_c_PH": 5.0, "in_c_CH": 8.0}, {"T": 5.0, "M": 5.0, "CH": 8.0}),
            (False, {"in_c_PH": 5.0, "in_c_CH": 8.0}, {"PH": 5.0, "CH": 8.0}),
        ],
    )
    def test_each_form_has_its_own_cost(self, split, costs, expected):
        eco, tank = _run_flash_tank(costs, split)
        inlet = eco.connections["in"]
        for label, c in expected.items():
            assert inlet[f"c_{label}"] * 1e9 == pytest.approx(c)
            E_label = inlet["m"] * inlet[f"e_{label}"]
            assert inlet[f"C_{label}"] == pytest.approx(c * 1e-9 * E_label)
        assert inlet["C_TOT"] == pytest.approx(sum(inlet[f"C_{label}"] for label in expected))
        assert inlet["c_TOT"] == pytest.approx(inlet["C_TOT"] / inlet["E"])
        # The chemical exergy passes through the tank at the cost it entered with.
        for outlet in ("vap", "liq"):
            assert eco.connections[outlet]["c_CH"] * 1e9 == pytest.approx(8.0)
        residual, balanced = eco.check_cost_balance(tol=1e-9)["FT"]
        assert balanced, f"residual={residual}"
        assert pytest.approx(tank.C_F + tank.Z_costs) == tank.C_P

    @pytest.mark.parametrize("split", [True, False])
    def test_the_same_cost_for_every_form_is_the_cost_of_the_stream(self, split):
        forms = {"in_c_T": 5.0, "in_c_M": 5.0} if split else {"in_c_PH": 5.0}
        eco_c, _ = _run_flash_tank({"in_c": 5.0}, split)
        eco_forms, _ = _run_flash_tank({**forms, "in_c_CH": 5.0}, split)
        for name, conn in eco_c.connections.items():
            for key in ("C_PH", "C_CH", "C_TOT", "c_TOT"):
                assert eco_forms.connections[name][key] == pytest.approx(conn[key])

    @pytest.mark.parametrize("split", [True, False])
    def test_a_form_without_its_own_cost_takes_c(self, split):
        eco, _ = _run_flash_tank({"in_c": 3.0, "in_c_CH": 8.0}, split)
        inlet = eco.connections["in"]
        for label in ("T", "M") if split else ("PH",):
            assert inlet[f"c_{label}"] * 1e9 == pytest.approx(3.0)
        assert inlet["c_CH"] * 1e9 == pytest.approx(8.0)

    def test_each_form_may_have_its_own_unit(self):
        eco, _ = _run_flash_tank({"in_c": 3.0, "in_c_CH": 28.8, "in_c_CH_unit": "EUR / MWh"})
        assert eco.connections["in"]["c_CH"] * 1e9 == pytest.approx(8.0)

    def test_a_missing_form_without_c_is_named(self):
        with pytest.raises(ValueError, match=r"mandatory but not provided.*give 'in_c' or 'in_c_M'\."):
            _run_flash_tank({"in_c_T": 4.0, "in_c_CH": 8.0})

    def test_a_thermal_cost_without_the_split_raises(self):
        with pytest.raises(ValueError, match="not split.*Give 'in_c_PH' instead"):
            _run_flash_tank({"in_c_T": 4.0, "in_c_M": 6.0, "in_c_CH": 8.0}, split=False)

    def test_the_physical_cost_together_with_a_thermal_cost_raises(self):
        with pytest.raises(ValueError, match="'in_c_PH' stands for 'in_c_T' and 'in_c_M' together"):
            _run_flash_tank({"in_c_PH": 5.0, "in_c_T": 4.0, "in_c_CH": 8.0})

    def test_a_chemical_cost_without_chemical_exergy_is_ignored(self, caplog):
        with caplog.at_level(logging.WARNING):
            eco, _ = _run_flash_tank({"in_c": 5.0, "in_c_CH": 8.0}, e_CH=None)
        assert "'in_c_CH' is ignored" in caplog.text
        assert "C_CH" not in eco.connections["in"]
        assert eco.connections["in"]["c_T"] * 1e9 == pytest.approx(5.0)


# =============================================================================
# Group D: construct_matrix() Tests
# =============================================================================


class TestConstructMatrix:
    def test_matrix_dimensions(self, exergoecon, valid_costs):
        """A is (num_variables × num_variables), b has length num_variables."""
        exergoecon.initialize_cost_variables()
        exergoecon.assign_user_costs(valid_costs)
        exergoecon.construct_matrix()
        n = exergoecon.num_variables
        assert exergoecon._A.shape == (n, n)
        assert exergoecon._b.shape == (n,)

    def test_cost_balance_rows(self, exergoecon, valid_costs):
        """Cost balance rows: inlet +1, outlet -1, b = -Z_costs."""
        exergoecon.initialize_cost_variables()
        exergoecon.assign_user_costs(valid_costs)
        exergoecon.construct_matrix()
        # Find the compressor's cost balance row
        comp_c1 = exergoecon.components["C1"]
        row = comp_c1.exergy_cost_line
        # b should be -Z_costs
        assert exergoecon._b[row] == pytest.approx(-comp_c1.Z_costs)

    def test_boundary_equations(self, exergoecon, valid_costs):
        """Input streams generate boundary condition equations."""
        exergoecon.initialize_cost_variables()
        exergoecon.assign_user_costs(valid_costs)
        exergoecon.construct_matrix()
        # Check that boundary equations exist in equations dict
        boundary_eqs = [eq for eq in exergoecon.equations.values() if eq.get("kind") == "boundary"]
        assert len(boundary_eqs) > 0

    def test_aux_equations_called(self, exergoecon, valid_costs):
        """Equation counter advances and equations dict populated with aux rules."""
        exergoecon.initialize_cost_variables()
        exergoecon.assign_user_costs(valid_costs)
        exergoecon.construct_matrix()
        aux_eqs = [eq for eq in exergoecon.equations.values() if "aux" in eq.get("kind", "")]
        assert len(aux_eqs) > 0

    def test_equations_dict_populated(self, exergoecon, valid_costs):
        """All rows have entries in self.equations."""
        exergoecon.initialize_cost_variables()
        exergoecon.assign_user_costs(valid_costs)
        exergoecon.construct_matrix()
        # Every row index from 0..num_variables-1 should be in equations
        for i in range(exergoecon.num_variables):
            assert i in exergoecon.equations, f"Row {i} missing from equations dict"


# =============================================================================
# Group E: solve_exergoeconomic_analysis() Tests
# =============================================================================


class TestSolve:
    def test_solve_assigns_material_costs(self, exergoecon, valid_costs):
        """C_T, c_T, C_M, c_M, C_TOT, c_TOT set on material connections."""
        exergoecon.run(valid_costs)
        for name, conn in exergoecon.connections.items():
            if conn.get("kind") == "material":
                source = conn.get("source_component")
                target = conn.get("target_component")
                if source in exergoecon.components or target in exergoecon.components:
                    assert "C_T" in conn, f"C_T missing for connection {name}"
                    assert "c_T" in conn, f"c_T missing for connection {name}"
                    assert "C_M" in conn, f"C_M missing for connection {name}"
                    assert "c_M" in conn, f"c_M missing for connection {name}"
                    assert "C_TOT" in conn, f"C_TOT missing for connection {name}"
                    assert "c_TOT" in conn, f"c_TOT missing for connection {name}"

    def test_solve_assigns_power_costs(self, exergoecon, valid_costs):
        """C_TOT, c_TOT set on power connections."""
        exergoecon.run(valid_costs)
        for name, conn in exergoecon.connections.items():
            if conn.get("kind") == "power":
                source = conn.get("source_component")
                target = conn.get("target_component")
                if source in exergoecon.components or target in exergoecon.components:
                    assert "C_TOT" in conn, f"C_TOT missing for power {name}"
                    assert "c_TOT" in conn, f"c_TOT missing for power {name}"

    def test_solve_calls_exergoeconomic_balance(self, exergoecon, valid_costs):
        """Components have C_F, C_P, C_D, r, f after solve."""
        exergoecon.run(valid_costs)
        for comp in exergoecon.components.values():
            assert hasattr(comp, "C_F"), f"C_F missing on {comp.name}"
            assert hasattr(comp, "C_P"), f"C_P missing on {comp.name}"
            assert hasattr(comp, "C_D"), f"C_D missing on {comp.name}"
            assert hasattr(comp, "r"), f"r missing on {comp.name}"
            assert hasattr(comp, "f"), f"f missing on {comp.name}"

    def test_solve_system_costs(self, exergoecon, valid_costs):
        """system_costs dict has C_F, C_P, Z in currency/h."""
        exergoecon.run(valid_costs)
        assert "C_F" in exergoecon.system_costs
        assert "C_P" in exergoecon.system_costs
        assert "Z" in exergoecon.system_costs
        # Z should match sum of all Z costs converted to currency/h
        expected_Z = valid_costs["C1_Z"] + valid_costs["T1_Z"]
        assert exergoecon.system_costs["Z"] == pytest.approx(expected_Z, rel=1e-6)

    def test_solve_cost_balance_cp_eq_cf_plus_z(self, exergoecon, valid_costs):
        """System-level: C_P ≈ C_F + Z."""
        exergoecon.run(valid_costs)
        sc = exergoecon.system_costs
        assert sc["C_P"] == pytest.approx(sc["C_F"] + sc["Z"], abs=1e-3)

    def test_solve_zero_exergy_no_division_error(self, mock_exergoecon_component_data, mock_exergoecon_connection_data):
        """Connections with E=0 don't crash."""
        # Connection "1" already has E=0 (ambient air with zero exergy)
        ea = ExergyAnalysis(
            mock_exergoecon_component_data,
            mock_exergoecon_connection_data,
            298.15,
            101325,
            split_physical_exergy=True,
        )
        ea.analyse({"inputs": ["1", "P_in"], "outputs": []}, {"inputs": ["P_out", "3"], "outputs": []})
        eco = ExergoeconomicAnalysis(ea)
        costs = {"C1_Z": 80.0, "T1_Z": 100.0, "1_c": 0.0, "P_in_c": 5.0}
        eco.run(costs)  # Should not raise

    def test_solve_loss_cost_distribution(self, mock_exergoecon_component_data, mock_exergoecon_connection_data):
        """Loss stream C_TOT distributed to product streams."""
        ea = ExergyAnalysis(
            mock_exergoecon_component_data,
            mock_exergoecon_connection_data,
            298.15,
            101325,
            split_physical_exergy=True,
        )
        fuel = {"inputs": ["1", "P_in"], "outputs": []}
        product = {"inputs": ["P_out"], "outputs": []}
        loss = {"inputs": ["3"], "outputs": []}
        ea.analyse(fuel, product, loss)
        eco = ExergoeconomicAnalysis(ea)
        costs = {"C1_Z": 80.0, "T1_Z": 100.0, "1_c": 0.0, "P_in_c": 5.0}
        eco.run(costs)
        # After loss distribution, P_out should have received the loss cost share
        assert eco.system_costs["C_P"] == pytest.approx(eco.system_costs["C_F"] + eco.system_costs["Z"], abs=1e-3)


# =============================================================================
# Group F: run() Tests
# =============================================================================


class TestRun:
    def test_run_full_workflow(self, exergoecon, valid_costs):
        """system_costs populated after run."""
        exergoecon.run(valid_costs)
        assert hasattr(exergoecon, "system_costs")
        assert exergoecon.system_costs["C_F"] > 0 or exergoecon.system_costs["Z"] > 0

    def test_run_with_allow_singular(self, exergoecon, valid_costs):
        """Flag passed through correctly (no error for well-formed system)."""
        exergoecon.run(valid_costs, allow_singular=True)
        assert hasattr(exergoecon, "system_costs")

    def test_run_missing_costs_raises(self, exergoecon):
        """Missing costs raise ValueError."""
        with pytest.raises(ValueError):
            exergoecon.run({})


# =============================================================================
# Group G: check_cost_balance() Tests
# =============================================================================


class TestCheckCostBalance:
    def test_check_cost_balance_all_satisfied(self, exergoecon, valid_costs):
        """All components balanced after successful solve."""
        exergoecon.run(valid_costs)
        balances = exergoecon.check_cost_balance()
        for name, (residual, is_balanced) in balances.items():
            assert is_balanced, f"Component {name} not balanced: residual={residual}"

    def test_check_cost_balance_custom_tolerance(self, exergoecon, valid_costs):
        """Custom tol parameter works."""
        exergoecon.run(valid_costs)
        balances = exergoecon.check_cost_balance(tol=1e-3)
        for name, (residual, is_balanced) in balances.items():
            assert is_balanced

    def test_check_cost_balance_relative_tolerance(self, exergoecon, valid_costs):
        """A residual within the relative tolerance, e.g. round-off of simulation data, passes."""
        exergoecon.run(valid_costs)
        name, comp = next((n, c) for n, c in exergoecon.components.items() if not isinstance(c, CycleCloser))
        comp.Z_costs += 1e-7 * max(abs(comp.C_in), abs(comp.C_out))
        assert exergoecon.check_cost_balance(tol=0.0)[name][1]
        assert not exergoecon.check_cost_balance(tol=0.0, rel_tol=0.0)[name][1]

    def test_check_cost_balance_skips_cyclecloser(self, exergoecon, valid_costs):
        """CycleCloser excluded from checks."""
        exergoecon.run(valid_costs)
        balances = exergoecon.check_cost_balance()
        # No CycleCloser in our system, but verify pattern works
        for name in balances:
            comp = exergoecon.components.get(name)
            assert not isinstance(comp, CycleCloser)


# =============================================================================
# Group H: exergoeconomic_results() Tests
# =============================================================================


class TestExergoeconomicResults:
    def test_returns_four_dataframes(self, exergoecon, valid_costs):
        """Returns tuple of 4 DataFrames."""
        exergoecon.run(valid_costs)
        result = exergoecon.exergoeconomic_results(print_results=False)
        assert len(result) == 4
        for df in result:
            assert isinstance(df, pd.DataFrame)

    def test_component_columns(self, exergoecon, valid_costs):
        """Correct column names including currency."""
        exergoecon.run(valid_costs)
        df_comp, _, _, _ = exergoecon.exergoeconomic_results(print_results=False)
        expected_cols = [
            "C_F [EUR/h]",
            "C_P [EUR/h]",
            "C_D [EUR/h]",
            "Z [EUR/h]",
            "Z_diss [EUR/h]",
            "C_D+Z [EUR/h]",
            "f [%]",
            "r [%]",
            "c_F [EUR/GJ]",
            "c_P [EUR/GJ]",
        ]
        for col in expected_cols:
            assert col in df_comp.columns, f"Column '{col}' missing from component results"

    def test_undefined_r_stays_nan(self, exergoecon, valid_costs):
        """A component without a product has no r: it is shown as NaN, not as infinite."""
        exergoecon.run(valid_costs)
        name, comp = next(iter(exergoecon.exergy_analysis.components.items()))
        comp.r = np.nan
        df_comp, _, _, _ = exergoecon.exergoeconomic_results(print_results=False)
        assert np.isnan(df_comp.loc[df_comp["Component"] == name, "r [%]"].iloc[0])

    def test_tot_row_present(self, exergoecon, valid_costs):
        """TOT row exists with system totals."""
        exergoecon.run(valid_costs)
        df_comp, _, _, _ = exergoecon.exergoeconomic_results(print_results=False)
        tot_rows = df_comp[df_comp["Component"] == "TOT"]
        assert len(tot_rows) == 1

    def test_material_cost_columns(self, exergoecon, valid_costs):
        """Material connections table has cost columns."""
        exergoecon.run(valid_costs)
        _, _, df_mat2, _ = exergoecon.exergoeconomic_results(print_results=False)
        expected = ["C^T [EUR/h]", "C^M [EUR/h]", "C^TOT [EUR/h]", "c^T [EUR/GJ_ex]", "c^M [EUR/GJ_ex]"]
        for col in expected:
            assert col in df_mat2.columns, f"Column '{col}' missing from material cost results"

    def test_non_material_columns(self, exergoecon, valid_costs):
        """Non-material table has C^TOT, c^TOT."""
        exergoecon.run(valid_costs)
        _, _, _, df_non_mat = exergoecon.exergoeconomic_results(print_results=False)
        assert "C^TOT [EUR/h]" in df_non_mat.columns
        assert "c^TOT [EUR/GJ_ex]" in df_non_mat.columns

    def test_custom_currency_in_headers(self, analyzed_exergy, valid_costs):
        """Currency appears in column headers."""
        eco = ExergoeconomicAnalysis(analyzed_exergy, currency="USD")
        eco.run(valid_costs)
        df_comp, _, _, _ = eco.exergoeconomic_results(print_results=False)
        assert "C_F [USD/h]" in df_comp.columns

    def test_print_false_no_output(self, exergoecon, valid_costs, capsys):
        """print_results=False produces no stdout."""
        exergoecon.run(valid_costs)
        exergoecon.exergoeconomic_results(print_results=False)
        captured = capsys.readouterr()
        assert captured.out == ""


# =============================================================================
# Group I: evaluate_results() Tests
# =============================================================================


class TestEvaluateResults:
    def test_evaluate_default_sort_cd_plus_z(self, exergoecon, valid_costs):
        """Returns DataFrame sorted by C_D+Z descending."""
        exergoecon.run(valid_costs)
        df = exergoecon.evaluate_results()
        vals = df["C_D+Z [EUR/h]"].values
        assert all(vals[i] >= vals[i + 1] for i in range(len(vals) - 1))

    def test_evaluate_sort_by_all_options(self, exergoecon, valid_costs):
        """All 5 sort options work."""
        exergoecon.run(valid_costs)
        for sort_by in ["C_D+Z", "C_D", "Z", "r", "f"]:
            df = exergoecon.evaluate_results(sort_by=sort_by)
            assert isinstance(df, pd.DataFrame)
            assert len(df) > 0

    def test_evaluate_invalid_sort_raises(self, exergoecon, valid_costs):
        """Invalid sort_by raises ValueError."""
        exergoecon.run(valid_costs)
        with pytest.raises(ValueError, match="Invalid sort_by"):
            exergoecon.evaluate_results(sort_by="invalid")

    def test_evaluate_top_n_limits_output(self, exergoecon, valid_costs, capsys):
        """top_n limits printed rows."""
        exergoecon.run(valid_costs)
        exergoecon.evaluate_results(top_n=1)
        captured = capsys.readouterr()
        assert "Top 1" in captured.out

    def test_evaluate_excludes_tot_row(self, exergoecon, valid_costs):
        """TOT row not in returned DataFrame."""
        exergoecon.run(valid_costs)
        df = exergoecon.evaluate_results()
        assert "TOT" not in df["Component"].values


# =============================================================================
# Group J: detect_linear_dependencies() Tests
# =============================================================================


class TestDetectLinearDependencies:
    def test_full_rank_system(self, exergoecon, valid_costs):
        """Well-formed system: zero_rows/columns empty, rank = num_variables."""
        exergoecon.initialize_cost_variables()
        exergoecon.assign_user_costs(valid_costs)
        exergoecon.construct_matrix()
        deps = exergoecon.detect_linear_dependencies()
        assert deps["zero_rows"] == []
        assert deps["zero_columns"] == []
        assert deps["matrix_rank"] == exergoecon.num_variables

    def test_detect_zero_row(self, exergoecon, valid_costs):
        """Manually zeroed row detected."""
        exergoecon.initialize_cost_variables()
        exergoecon.assign_user_costs(valid_costs)
        exergoecon.construct_matrix()
        # Zero out a row
        exergoecon._A[0, :] = 0
        deps = exergoecon.detect_linear_dependencies()
        assert 0 in deps["zero_rows"]

    def test_print_dependency_report_runs(self, exergoecon, valid_costs, capsys):
        """No crash, produces output."""
        exergoecon.initialize_cost_variables()
        exergoecon.assign_user_costs(valid_costs)
        exergoecon.construct_matrix()
        exergoecon.print_dependency_report()
        captured = capsys.readouterr()
        assert len(captured.out) > 0


# =============================================================================
# Group K: print_equations() and print_variables() Tests
# =============================================================================


class TestPrintHelpers:
    def test_print_equations_returns_dict(self, exergoecon, valid_costs):
        """Returns dict with sorted keys."""
        exergoecon.initialize_cost_variables()
        exergoecon.assign_user_costs(valid_costs)
        exergoecon.construct_matrix()
        eqs = exergoecon.print_equations()
        assert isinstance(eqs, dict)
        keys = list(eqs.keys())
        assert keys == sorted(keys)

    def test_print_variables_returns_dict(self, exergoecon, valid_costs):
        """Returns dict with integer keys mapping to variable names."""
        exergoecon.initialize_cost_variables()
        vars_dict = exergoecon.print_variables()
        assert isinstance(vars_dict, dict)
        for k, v in vars_dict.items():
            assert isinstance(k, int)
            assert isinstance(v, str)


# =============================================================================
# Integration Tests
# =============================================================================

CGAM_JSON = os.path.join(os.path.dirname(__file__), "../examples/exergoeconomic_analysis/cgam/cgam.json")
CGAM_COSTS = {
    "AC_Z": 56.99,
    "CC_Z": 4.40,
    "EXP_Z": 48.16,
    "APH_Z": 12.26,
    "EV_Z": 11.476,
    "PH_Z": 5.454,
    "GEN_Z": 0.0,
    "1_c": 0.0,
    "8_c": 0.0,
    "10_c": 3.8635,
    "10b_c": 3.8635,
}


def _run_cgam(tmp_path, split, change=None):
    """Exergoeconomic analysis of the CGAM process, after ``change`` has edited its data."""
    with open(CGAM_JSON) as f:
        data = json.load(f)
    if change is not None:
        change(data)
    path = tmp_path / "cgam.json"
    path.write_text(json.dumps(data))
    ean = ExergyAnalysis.from_json(str(path), split_physical_exergy=split)
    fuel = [name for name in ("10", "10b", "1", "8") if name in data["connections"]]
    loss = [name for name in ("7", "ash") if name in data["connections"]]
    ean.analyse(
        E_F={"inputs": fuel, "outputs": []},
        E_P={"inputs": ["E1", "9"], "outputs": []},
        E_L={"inputs": loss, "outputs": []},
    )
    eco = ExergoeconomicAnalysis(ean)
    eco.run(CGAM_COSTS)
    return eco


def _fuel_in_two_inlets(data):
    """The fuel enters through two equal inlets, as through two burners."""
    fuel = data["connections"]["10"]
    fuel["m"] /= 2
    data["connections"]["10b"] = dict(fuel, name="10b", source_component="FUEL_2", target_connector=2)


def _air_without_chemical_exergy(data):
    """The air has the composition of the environment, so no chemical exergy."""
    for name in ("1", "2", "3"):
        data["connections"][name]["e_CH"] = 0.0


def _fuel_without_mechanical_exergy(data):
    """The fuel brings no mechanical exergy."""
    fuel = data["connections"]["10"]
    fuel["e_M"] = 0.0
    fuel["e_PH"] = fuel["e_T"]


class TestCombustionChamberMixing:
    """The combustion gas takes the mass-weighted specific costs of all inlets for its M and CH exergy."""

    @pytest.mark.parametrize("split", [True, False])
    def test_fuel_in_two_inlets_gives_the_same_costs(self, tmp_path, split):
        one, two = _run_cgam(tmp_path, split), _run_cgam(tmp_path, split, _fuel_in_two_inlets)
        for label in ("T", "M", "CH") if split else ("PH", "CH"):
            assert two.connections["4"][f"c_{label}"] == pytest.approx(one.connections["4"][f"c_{label}"])
        for product in ("E1", "9"):
            assert two.connections[product]["c_TOT"] == pytest.approx(one.connections[product]["c_TOT"])

    @pytest.mark.parametrize("split", [True, False])
    def test_air_without_chemical_exergy_leaves_the_cost_to_the_fuel(self, tmp_path, split):
        eco = _run_cgam(tmp_path, split, _air_without_chemical_exergy)
        fuel, air, gas = (eco.connections[name] for name in ("10", "3", "4"))
        assert gas["c_CH"] == pytest.approx(fuel["m"] / (fuel["m"] + air["m"]) * fuel["c_CH"])

    def test_fuel_without_mechanical_exergy_leaves_the_cost_to_the_air(self, tmp_path):
        eco = _run_cgam(tmp_path, True, _fuel_without_mechanical_exergy)
        fuel, air, gas = (eco.connections[name] for name in ("10", "3", "4"))
        assert gas["c_M"] == pytest.approx(air["m"] / (fuel["m"] + air["m"]) * air["c_M"])


def _ash_outlet(data):
    """Hot ash with some unburnt carbon leaves the combustion chamber at outlet 1 to the surroundings."""
    data["connections"]["ash"] = {
        "kind": "material",
        "source_component": "CC",
        "source_connector": 1,
        "target_component": None,
        "target_connector": None,
        "m": 0.05,
        "T": 1200.0,
        "p": 101325.0,
        "h": 1.0e6,
        "e_T": 6.0e5,
        "e_M": 0.0,
        "e_PH": 6.0e5,
        "e_CH": 2.0e6,
    }


def _exergy(stream, *forms):
    return stream["m"] * sum(stream[f"e_{form}"] for form in forms)


class TestCombustionChamberAsh:
    """Ash at outlet 1 is heated with the gas.

    The increase of its physical exergy is product, its chemical exergy is subtracted from the fuel (SPECO,
    gasification reactor with separate physical and chemical exergy).
    """

    @pytest.mark.parametrize("split", [True, False])
    def test_ash_follows_the_speco_cost_rules(self, tmp_path, caplog, split):
        eco = _run_cgam(tmp_path, split, _ash_outlet)
        ean = eco.exergy_analysis
        cc = ean.components["CC"]
        air, fuel, gas, ash = (eco.connections[name] for name in ("3", "10", "4", "ash"))

        # Product: rise of the physical (thermal) exergy from all inlets to gas and ash. Fuel: decrease of
        # the chemical (and mechanical) exergy, the ash included.
        phys = "T" if split else "PH"
        decrease = ("CH", "M") if split else ("CH",)
        E_P = _exergy(gas, phys) + _exergy(ash, phys) - _exergy(air, phys) - _exergy(fuel, phys)
        E_F = sum(_exergy(s, *decrease) for s in (air, fuel)) - sum(_exergy(s, *decrease) for s in (gas, ash))
        assert pytest.approx(E_P) == cc.E_P
        assert pytest.approx(E_F) == cc.E_F
        E_ash = _exergy(ash, "PH", "CH")
        E_in = _exergy(air, "PH", "CH") + _exergy(fuel, "PH", "CH")
        assert pytest.approx(E_in - _exergy(gas, "PH", "CH") - E_ash) == cc.E_D
        assert sum(comp.E_D for comp in ean.components.values()) == pytest.approx(ean.E_D)
        assert pytest.approx(_exergy(eco.connections["7"], "PH", "CH") + E_ash) == ean.E_L

        # One row per cost variable, and the cost balances close for each component and the system.
        assert len(eco.equations) == eco.num_variables
        assert "not fulfilled" not in caplog.text
        C_in = sum(stream["C_PH"] + stream["C_CH"] for stream in (air, fuel))
        assert C_in + cc.Z_costs == pytest.approx(sum(stream["C_PH"] + stream["C_CH"] for stream in (gas, ash)))
        assert pytest.approx(cc.C_F + cc.Z_costs) == cc.C_P
        costs = eco.system_costs
        assert costs["C_P"] == pytest.approx(costs["C_F"] + costs["Z"])

        # Chemical exergy of the ash at the specific cost of the fuel (SPECO eq. 48).
        assert ash["c_CH"] == pytest.approx(fuel["c_CH"])
        # Increase of its physical exergy at the specific cost of the gas's increase (SPECO eq. 49a).
        k = ash["m"] / fuel["m"]
        c_ash = (ash[f"C_{phys}"] - k * fuel[f"C_{phys}"]) / (_exergy(ash, phys) - k * _exergy(fuel, phys))
        C_gas = gas[f"C_{phys}"] - air[f"C_{phys}"] - fuel[f"C_{phys}"] + k * fuel[f"C_{phys}"]
        E_gas = _exergy(gas, phys) - _exergy(air, phys) - _exergy(fuel, phys) + k * _exergy(fuel, phys)
        assert c_ash == pytest.approx(C_gas / E_gas)
        if split:
            assert ash["C_M"] == pytest.approx(0, abs=1e-12)  # no mechanical exergy, no cost


class TestIntegration:
    @pytest.fixture
    def json_example_path(self):
        """Path to the JSON example with pre-defined Z costs."""
        return os.path.abspath(
            os.path.join(os.path.dirname(__file__), "../examples/exergoeconomic_analysis/cgam/cgam.json")
        )

    @pytest.fixture
    def json_example_costs(self):
        """Pre-defined costs from cgam_exergoeconomic.py."""
        return {
            "AC_Z": 49.874,
            "CC_Z": 4.508,
            "EXP_Z": 49.911,
            "APH_Z": 11.899,
            "EV_Z": 11.843,
            "PH_Z": 5.629,
            "GEN_Z": 0.0,
            "1_c": 0.0,
            "10_c": 3.8635,
            "8_c": 0.0,
        }

    def test_json_example_exergoeconomic_full_workflow(self, json_example_path, json_example_costs):
        """Full workflow: load, analyse, run exergoeconomic, verify results."""
        ean = ExergyAnalysis.from_json(json_example_path)
        fuel = {"inputs": ["10", "1", "8"], "outputs": []}
        product = {"inputs": ["E1", "9"], "outputs": []}
        loss = {"inputs": ["7"], "outputs": []}
        ean.analyse(E_F=fuel, E_P=product, E_L=loss)

        eco = ExergoeconomicAnalysis(ean)
        eco.run(json_example_costs)

        # Verify system costs populated
        assert "C_F" in eco.system_costs
        assert "C_P" in eco.system_costs
        assert "Z" in eco.system_costs

        # Cost balance satisfied
        sc = eco.system_costs
        assert sc["C_P"] == pytest.approx(sc["C_F"] + sc["Z"], abs=0.1)

        # 4 DataFrames returned
        result = eco.exergoeconomic_results(print_results=False)
        assert len(result) == 4

        # Component cost balances (use relaxed tolerance for real-world numerical precision)
        balances = eco.check_cost_balance(tol=0.05)
        for name, (residual, is_balanced) in balances.items():
            assert is_balanced, f"Component {name} not balanced: residual={residual}"

    def test_json_example_numerical_values_positive(self, json_example_path, json_example_costs):
        """All C_F, C_P, Z values > 0 and finite."""
        ean = ExergyAnalysis.from_json(json_example_path)
        fuel = {"inputs": ["10", "1", "8"], "outputs": []}
        product = {"inputs": ["E1", "9"], "outputs": []}
        loss = {"inputs": ["7"], "outputs": []}
        ean.analyse(E_F=fuel, E_P=product, E_L=loss)

        eco = ExergoeconomicAnalysis(ean)
        eco.run(json_example_costs)

        sc = eco.system_costs
        assert sc["C_F"] > 0
        assert sc["C_P"] > 0
        assert sc["Z"] > 0
        assert np.isfinite(sc["C_F"])
        assert np.isfinite(sc["C_P"])
        assert np.isfinite(sc["Z"])

    def test_json_example_evaluate_results(self, json_example_path, json_example_costs):
        """evaluate_results() returns valid sorted DataFrame."""
        ean = ExergyAnalysis.from_json(json_example_path)
        fuel = {"inputs": ["10", "1", "8"], "outputs": []}
        product = {"inputs": ["E1", "9"], "outputs": []}
        loss = {"inputs": ["7"], "outputs": []}
        ean.analyse(E_F=fuel, E_P=product, E_L=loss)

        eco = ExergoeconomicAnalysis(ean)
        eco.run(json_example_costs)

        df = eco.evaluate_results(top_n=3, sort_by="C_D+Z")
        assert isinstance(df, pd.DataFrame)
        assert len(df) > 0
        assert "TOT" not in df["Component"].values
        # Values should be finite
        for val in df["C_D+Z [EUR/h]"].values:
            assert np.isfinite(val)


# =============================================================================
# Cost of dissipative components charged to the components they serve
# =============================================================================

HEATPUMP_COSTS = {
    "COMP_Z": 43.4,
    "COND_Z": 17.36,
    "EVA_Z": 21.7,
    "FAN_Z": 5.79,
    "MOT1_Z": 3.62,
    "MOT2_Z": 8.68,
    "MOT3_Z": 1.16,
    "PUMP_Z": 2.17,
    "VAL_Z": 0.72,
    "e1_c": 43.67,
    "11_c": 0.0,
    "21_c": 0.0,
}


def _run_heatpump(split):
    """Exergoeconomic analysis of the heat pump example, whose evaporator is dissipative."""
    path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "../examples/exergoeconomic_analysis/heatpump/hp.json")
    )
    ean = ExergyAnalysis.from_json(path, split_physical_exergy=split)
    ean.analyse(
        E_F={"inputs": ["e1"], "outputs": []},
        E_P={"inputs": ["23"], "outputs": ["21"]},
        E_L={"inputs": ["13"], "outputs": ["11"]},
    )
    eco = ExergoeconomicAnalysis(ean)
    eco.run(HEATPUMP_COSTS)
    return eco


class TestDissipativeShare:
    """The cost a component is charged for a dissipative component enters its cost balance, not its f."""

    @pytest.mark.parametrize("split", [True, False])
    def test_the_shares_add_up_to_the_cost_of_the_dissipative_components(self, split):
        eco = _run_heatpump(split)
        dissipative = [comp for comp in eco.components.values() if getattr(comp, "is_dissipative", False)]
        assert dissipative
        charged = sum(comp.Z_diss for comp in eco.components.values())
        assert charged == pytest.approx(sum(comp.C_diff for comp in dissipative))

    def test_a_source_left_out_of_the_charged_components_keeps_its_cost_balance(self):
        """The C_diff column of a dissipative component is not a cost of the streams that enter it."""
        path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "../examples/exergoeconomic_analysis/heatpump/hp.json")
        )
        ean = ExergyAnalysis.from_json(path, split_physical_exergy=True)
        ean.analyse(
            E_F={"inputs": ["e1"], "outputs": []},
            E_P={"inputs": ["23"], "outputs": ["21"]},
            E_L={"inputs": ["13"], "outputs": ["11"]},
        )
        # Without an exergy destruction the fan and the valve upstream of the evaporator are not charged.
        for name in ("FAN", "VAL"):
            ean.components[name].E_D = np.nan
        eco = ExergoeconomicAnalysis(ean)
        eco.run(HEATPUMP_COSTS)
        assert eco.components["FAN"].Z_diss == 0
        assert sum(comp.Z_diss for comp in eco.components.values()) == pytest.approx(eco.components["EVA"].C_diff)

    @pytest.mark.parametrize("split", [True, False])
    def test_f_compares_only_investment_and_exergy_destruction(self, split):
        """f = Z / (Z + C_D) with the investment of the component only (Bejan et al., eq. 8.28)."""
        eco = _run_heatpump(split)
        served = [comp for comp in eco.components.values() if comp.Z_diss > 0]
        assert served
        for comp in served:
            assert comp.f == pytest.approx(comp.Z_costs / (comp.Z_costs + comp.C_D))

    @pytest.mark.parametrize("split", [True, False])
    def test_r_contains_the_share(self, split):
        """(c_P - c_F) E_P = C_D + Z + Z_diss for every component with a cost balance."""
        eco = _run_heatpump(split)
        for comp in eco.components.values():
            if hasattr(comp, "exergy_cost_line") and not getattr(comp, "is_dissipative", False):
                assert comp.r * comp.c_F * comp.E_P == pytest.approx(comp.C_D + comp.Z_costs + comp.Z_diss)

    def test_the_results_table_shows_the_share_next_to_Z(self):
        eco = _run_heatpump(True)
        df, _, _, _ = eco.exergoeconomic_results(print_results=False)
        columns = list(df.columns)
        assert columns.index("Z_diss [EUR/h]") == columns.index("Z [EUR/h]") + 1
        rows = df[df["Component"] != "TOT"]
        # C_D+Z of the dissipative component already contains the shares, so they are not added again.
        total = rows["C_D [EUR/h]"] + rows["Z [EUR/h]"]
        assert rows["C_D+Z [EUR/h]"].to_numpy() == pytest.approx(total.to_numpy())
        # The shares stay inside the plant, so its total Z is the sum of the component costs.
        tot = df[df["Component"] == "TOT"].iloc[0]
        assert tot["Z [EUR/h]"] == pytest.approx(sum(v for k, v in HEATPUMP_COSTS.items() if k.endswith("_Z")))
        assert np.isnan(tot["Z_diss [EUR/h]"])

    def test_without_a_dissipative_component_nothing_is_charged(self, exergoecon, valid_costs):
        exergoecon.run(valid_costs)
        for comp in exergoecon.components.values():
            assert comp.Z_diss == 0
            assert comp.f == pytest.approx(comp.Z_costs / (comp.Z_costs + comp.C_D))

    @pytest.mark.parametrize("name", ["solar_tower_ebs", "parabolic_tespy"])
    def test_with_two_dissipative_components_each_share_is_what_the_matrix_charges(self, name):
        eco = _run_solar(name)
        columns = {
            int(i): v.replace("dissipative_", "", 1) for i, v in eco.variables.items() if v.startswith("dissipative_")
        }
        assert len(columns) == 2
        C_diff = {col: eco.components[comp].C_diff for col, comp in columns.items()}
        for comp in eco.components.values():
            if getattr(comp, "is_dissipative", False) or not hasattr(comp, "exergy_cost_line"):
                assert comp.Z_diss == 0
                continue
            charged = sum(eco._A[comp.exergy_cost_line, col] * cost for col, cost in C_diff.items())
            assert comp.Z_diss == pytest.approx(charged)
            # Mixer and deaerator take their product cost from the balance, the others from their streams.
            if not isinstance(comp, Mixer | Deaerator) and np.isfinite(comp.C_P) and np.isfinite(comp.C_F):
                assert comp.Z_costs + comp.Z_diss == pytest.approx(comp.C_P - comp.C_F)
        assert sum(comp.Z_diss for comp in eco.components.values()) == pytest.approx(sum(C_diff.values()))


# =============================================================================
# Solar thermal plants
# =============================================================================

SOLAR_TOWER_COSTS = {
    "SF_Z": 1500.0,
    "ST_Z": 400.0,
    "SH_Z": 40.0,
    "EV_Z": 60.0,
    "ECO_Z": 30.0,
    "HPST_Z": 120.0,
    "IPST_Z": 90.0,
    "LPST_Z": 80.0,
    "COND_Z": 25.0,
    "AFTCOOL_Z": 4.0,
    "FWPH_Z": 10.0,
    "DEA_Z": 5.0,
    "THR_Z": 0.0,
    "PUMP_COND_Z": 2.0,
    "PUMP_FW_Z": 15.0,
    "PUMP_SF_Z": 5.0,
    "MOT_PUMP_COND_Z": 1.0,
    "MOT_PUMP_FW_Z": 3.0,
    "MOT_PUMP_SF_Z": 2.0,
    "GEN_Z": 50.0,
    "SF_Q_c": 0.0,
    "C1_c": 0.0,
}

PARABOLIC_COSTS = {
    "PARAB_Z": 2000.0,
    "PUMP_SF_Z": 5.0,
    "SH_Z": 40.0,
    "EV_Z": 60.0,
    "ECO_Z": 30.0,
    "HPST_Z": 120.0,
    "IPST_Z": 90.0,
    "LPST_Z": 80.0,
    "COND_Z": 25.0,
    "PUMP_COND_Z": 2.0,
    "DEA_Z": 5.0,
    "PUMP_FW_Z": 15.0,
    "AFTCOOL_Z": 4.0,
    "FWPH_Z": 10.0,
    "THR_Z": 0.0,
    "GEN_Z": 50.0,
    "MOT_PUMP_COND_Z": 1.0,
    "MOT_PUMP_FW_Z": 3.0,
    "MOT_PUMP_SF_Z": 2.0,
    "PARAB_Q_c": 0.0,
    "C1_c": 0.0,
}

SOLAR_PLANTS = {
    "solar_tower_ebs": ("SF", SOLAR_TOWER_COSTS, ("SF", "ST")),
    "parabolic_tespy": ("PARAB", PARABOLIC_COSTS, ("PARAB",)),
}


def _run_solar_with(name, costs):
    """Exergoeconomic analysis of one of the solar thermal example plants with the given costs."""
    fuel_stream = SOLAR_PLANTS.get(name, ("PARAB",))[0]
    path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), f"../examples/exergy_analysis/solar_thermal/{name}.json")
    )
    ean = ExergyAnalysis.from_json(path, split_physical_exergy=False)
    ean.analyse(
        E_F={"inputs": [fuel_stream], "outputs": []},
        E_P={"inputs": ["ETOT"], "outputs": []},
        E_L={"inputs": ["C2"], "outputs": ["C1"]},
    )
    eco = ExergoeconomicAnalysis(ean, currency="EUR")
    eco.run(costs)
    return eco


def _run_solar(name):
    """Exergoeconomic analysis of one of the solar thermal example plants."""
    return _run_solar_with(name, SOLAR_PLANTS[name][1])


class TestSolarThermalExergoeconomics:
    """The solar components close the cost matrix of a whole plant."""

    @pytest.mark.parametrize("name", SOLAR_PLANTS)
    def test_system_cost_balance_closes(self, name):
        eco = _run_solar(name)
        sc = eco.system_costs
        assert sc["C_P"] == pytest.approx(sc["C_F"] + sc["Z"], rel=1e-6)

    @pytest.mark.parametrize("name", SOLAR_PLANTS)
    def test_component_cost_balances_close(self, name):
        eco = _run_solar(name)
        for comp, (residual, balanced) in eco.check_cost_balance(tol=0.05).items():
            assert balanced, f"{comp} not balanced: residual={residual}"

    @pytest.mark.parametrize("name", SOLAR_PLANTS)
    def test_free_radiation_is_priced_into_the_product(self, name):
        """The radiation is free, so the whole product cost comes from the investment."""
        eco = _run_solar(name)
        _, costs, solar_components = SOLAR_PLANTS[name]
        assert eco.system_costs["C_F"] == pytest.approx(0.0, abs=1e-9)
        assert eco.system_costs["C_P"] == pytest.approx(sum(v for k, v in costs.items() if k.endswith("_Z")), rel=1e-9)
        for name_ in solar_components:
            comp = eco.components[name_]
            assert comp.C_P > 0 and np.isfinite(comp.C_P)
            assert np.isfinite(comp.f)

    @pytest.mark.parametrize("name", SOLAR_PLANTS)
    def test_results_are_produced(self, name):
        eco = _run_solar(name)
        assert len(eco.exergoeconomic_results(print_results=False)) == 4


# =============================================================================
# Parallel branches behind a header
# =============================================================================


def _header_stream(source, s_conn, target, t_conn, m, T, e_T, e_M):
    stream = _material(source, target, 0, m, e_T, e_M, T=T)
    stream["source_connector"], stream["target_connector"] = s_conn, t_conn
    return stream


def _header_plant(condensed, split_physical_exergy, header_branches=None):
    """Two collector branches between a distributing and a collecting header, with a bypass.

    The bypass leaves the distributing header and enters the collecting header as its main inlet,
    which is no branch. ``condensed`` models one branch standing in for both, as EBSILON does.
    """
    n, m_b, m_s, Q_b = 2, 2.0, 3.0, 4.0e5
    cold, hot, mixed = (450.0, 6.0e4, 6.0e3), (540.0, 1.2e5, 5.9e3), (510.0, 9.0e4, 5.8e3)
    branches = [""] if condensed else [str(k) for k in range(n)]
    conns = {
        "A2": _header_stream(None, None, "SPL", 0, n * m_b + m_s, *cold),
        "BYP": _header_stream("SPL", len(branches), "MRG", len(branches), m_s, *cold),
        "A5": _header_stream("MRG", 0, None, None, n * m_b + m_s, *mixed),
    }
    troughs = {}
    for k, b in enumerate(branches):
        conns[f"A3{b}"] = _header_stream("SPL", k, f"PT{b}", 0, m_b, *cold)
        conns[f"A4{b}"] = _header_stream(f"PT{b}", 0, "MRG", k, m_b, *hot)
        conns[f"PT{b}_Q"] = {
            "kind": "heat",
            "source_component": None,
            "target_component": f"PT{b}",
            "target_connector": 1,
            "energy_flow": Q_b * n / len(branches),
        }
        troughs[f"PT{b}"] = {"name": f"PT{b}", "Q_Solar": Q_b, "num_branches": n // len(branches)}
    header_branches = header_branches or n // len(branches)
    components = {
        "ParabolicTrough": troughs,
        "Splitter": {"SPL": {"name": "SPL", "num_branches": header_branches}},
        "Mixer": {"MRG": {"name": "MRG", "num_branches": header_branches}},
    }
    ean = ExergyAnalysis(components, conns, 298.15, 101325, split_physical_exergy=split_physical_exergy)
    ean.analyse(E_F={"inputs": [f"PT{b}_Q" for b in branches] + ["A2"]}, E_P={"inputs": ["A5"]})
    costs = {"MRG_Z": 1.0, "A2_c": 10.0}
    for b in branches:
        costs[f"PT{b}_Z"] = 50.0 / len(branches)
        costs[f"PT{b}_Q_c"] = 0.0
    eco = ExergoeconomicAnalysis(ean)
    eco.run(costs)
    return eco


def test_a_header_warns_if_its_num_branches_is_not_used(caplog):
    """The headers count the streams of the trough, so a different num_branches of a header is not used."""
    with caplog.at_level(logging.WARNING):
        _header_plant(condensed=True, split_physical_exergy=True)
    assert "is not used" not in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _header_plant(condensed=True, split_physical_exergy=True, header_branches=3)
    assert "num_branches = 3 of SPL is not used" in caplog.text
    assert "num_branches = 3 of MRG is not used" in caplog.text


@pytest.mark.parametrize("split_physical_exergy", [True, False])
def test_header_counts_a_branch_as_often_as_it_exists(split_physical_exergy):
    """One branch standing in for two gives the results of both branches modelled.

    The main inlet of the collecting header and the bypass outlet of the distributing header are
    no branches and count once.
    """
    condensed = _header_plant(True, split_physical_exergy)
    expanded = _header_plant(False, split_physical_exergy)
    mixer, reference = condensed.components["MRG"], expanded.components["MRG"]
    for key in ("E_F", "E_P", "E_D", "C_F", "C_P", "c_F", "c_P", "C_D", "r", "f"):
        assert getattr(mixer, key) == pytest.approx(getattr(reference, key), rel=1e-9), key
    assert mixer.C_F > 0
    assert pytest.approx(0.0, abs=1e-6) == condensed.components["SPL"].E_D
    for key in ("C_T", "C_M", "c_T", "c_M") if split_physical_exergy else ("C_PH", "c_PH"):
        assert condensed.connections["A5"][key] == pytest.approx(expanded.connections["A5"][key], rel=1e-9), key


# =============================================================================
# Storage
# =============================================================================


def _storage_streams(m_in, m_out):
    """Connection data of a storage with the given mass flows, in and out."""

    def stream(source, target, m, e_T, e_M):
        return {
            "kind": "material",
            "source_component": source,
            "source_connector": None if source is None else 0,
            "target_component": target,
            "target_connector": None if target is None else 0,
            "T": 500.0,
            "p": 1013250,
            "m": m,
            "e_T": e_T,
            "e_M": e_M,
            "e_PH": e_T + e_M,
            "E_T": m * e_T,
            "E_M": m * e_M,
            "E_PH": m * (e_T + e_M),
            "E": m * (e_T + e_M),
        }

    return {
        "1": stream(None, "ST", m_in, 150.0, 50.0),
        "2": stream("ST", None, m_out, 140.0, 40.0),
    }


def _run_storage(m_in, m_out, split_physical_exergy=True, Z=90.0):
    """Exergoeconomic analysis of a single storage between two boundaries."""
    components = {"Storage": {"ST": {"name": "ST", "type": "Storage"}}}
    ean = ExergyAnalysis(
        components,
        _storage_streams(m_in, m_out),
        298.15,
        101325,
        split_physical_exergy=split_physical_exergy,
    )
    ean.analyse(E_F={"inputs": ["1"], "outputs": []}, E_P={"inputs": ["2"], "outputs": []})
    eco = ExergoeconomicAnalysis(ean)
    eco.run({"ST_Z": Z, "1_c": 4.0})
    return eco, eco.components["ST"]


class TestStorage:
    """The stored exergy carries a cost variable of its own, so the balance closes."""

    @pytest.mark.parametrize("split", [True, False])
    @pytest.mark.parametrize(("m_in", "m_out"), [(10.0, 8.0), (8.0, 10.0), (10.0, 10.0)])
    def test_cost_balance_closes(self, m_in, m_out, split):
        eco, storage = _run_storage(m_in, m_out, split)
        residual, balanced = eco.check_cost_balance()["ST"]
        assert balanced, f"residual={residual}"

    def test_charging_produces_the_stored_exergy(self):
        eco, storage = _run_storage(10.0, 8.0)
        assert pytest.approx(storage.E_stored) == storage.E_P
        assert pytest.approx(storage.C_stored) == storage.C_P
        # The store is filled at the state of the outlet, so it is priced like it.
        outlet = eco.connections["2"]
        assert storage.C_stored / storage.E_stored == pytest.approx(outlet["C_T"] / outlet["E_T"])

    def test_discharging_is_fuelled_by_the_stored_exergy(self):
        eco, storage = _run_storage(8.0, 10.0)
        assert pytest.approx(storage.E_stored) == storage.E_F
        assert pytest.approx(storage.C_stored) == storage.C_F

    def test_holding_the_level_stores_nothing(self):
        eco, storage = _run_storage(10.0, 10.0)
        assert storage.E_stored == 0.0
        assert storage.C_stored == pytest.approx(0.0)
        assert pytest.approx(eco.connections["1"]["C_PH"]) == storage.C_F
        assert pytest.approx(eco.connections["2"]["C_PH"]) == storage.C_P

    @pytest.mark.parametrize("split", [True, False])
    def test_the_stored_exergy_gets_its_own_variable(self, split):
        eco, _ = _run_storage(10.0, 8.0, split)
        assert "stored_ST" in eco.variables.values()

    def test_indicators_are_finite(self):
        _, storage = _run_storage(10.0, 8.0)
        for name in ("c_F", "c_P", "C_D", "r", "f"):
            assert np.isfinite(getattr(storage, name)), name

    def test_aux_eqs_without_a_stored_variable_raises(self):
        _, storage = _run_storage(10.0, 8.0)
        del storage.stored_cost_index
        with pytest.raises(ValueError, match="no cost variable for its stored exergy"):
            storage.aux_eqs(np.zeros((1, 1)), np.zeros(1), 0, 298.15, {}, False, True)


# =============================================================================
# SteamGenerator
# =============================================================================

SG_Q = 1.0e8
SG_T_HOT = 1200.0


def _sg_stream(source, target, connector, m, e_T, e_M):
    return {
        "kind": "material",
        "source_component": source,
        "source_connector": connector if source else None,
        "target_component": target,
        "target_connector": connector if target else None,
        "T": 700.0,
        "p": 12000000,
        "m": m,
        "e_T": e_T,
        "e_M": e_M,
        "e_PH": e_T + e_M,
        "E_T": m * e_T,
        "E_M": m * e_M,
        "E_PH": m * (e_T + e_M),
        "E": m * (e_T + e_M),
    }


def _sg_connections(with_ip):
    conns = {
        "Q": {
            "kind": "heat",
            "source_component": None,
            "source_connector": None,
            "target_component": "SG",
            "target_connector": 3,
            "energy_flow": SG_Q,
            "E": None,
        },
        "fw": _sg_stream(None, "SG", 0, 60.0, 200000.0, 12000.0),
        "hp": _sg_stream("SG", None, 0, 58.0, 1400000.0, 10000.0),
        "drain": _sg_stream("SG", None, 2, 2.0, 900000.0, 9000.0),
    }
    if with_ip:
        conns["ip_in"] = _sg_stream(None, "SG", 1, 50.0, 700000.0, 3000.0)
        conns["ip"] = _sg_stream("SG", None, 1, 50.0, 1250000.0, 2800.0)
    return conns


def _run_steam_generator(with_ip=False, split_physical_exergy=True, T_hot=SG_T_HOT, Z=400.0):
    """Exergoeconomic analysis of a single steam generator between two boundaries."""
    components = {"SteamGenerator": {"SG": {"name": "SG", "type": "SteamGenerator", "T_hot": T_hot}}}
    ean = ExergyAnalysis(
        components,
        _sg_connections(with_ip),
        298.15,
        101325,
        split_physical_exergy=split_physical_exergy,
    )
    product = {"inputs": ["hp"] + (["ip"] if with_ip else []), "outputs": ["fw"] + (["ip_in"] if with_ip else [])}
    ean.analyse(E_F={"inputs": ["Q"], "outputs": []}, E_P=product, E_L={"inputs": ["drain"], "outputs": []})
    eco = ExergoeconomicAnalysis(ean)
    eco.run({"SG_Z": Z, "Q_c": 6.0, "fw_c": 3.0, **({"ip_in_c": 3.0} if with_ip else {})})
    return eco, eco.components["SG"]


class TestSteamGenerator:
    """The heat entering the component is its fuel, and the cost matrix closes."""

    def test_fuel_comes_from_the_heat_source_temperature(self):
        _, sg = _run_steam_generator()
        assert pytest.approx(SG_Q * (1 - 298.15 / SG_T_HOT)) == sg.E_F
        assert sg.E_D > 0

    @pytest.mark.parametrize("split", [True, False])
    def test_destruction_does_not_depend_on_the_split(self, split):
        _, with_split = _run_steam_generator(split_physical_exergy=True)
        _, without_split = _run_steam_generator(split_physical_exergy=False)
        assert pytest.approx(without_split.E_D) == with_split.E_D

    def test_without_a_heat_source_temperature_it_approximates_and_warns(self, caplog):
        with caplog.at_level(logging.WARNING):
            _, sg = _run_steam_generator(T_hot=None)
        assert "no heat source temperature T_hot" in caplog.text
        assert np.isfinite(sg.E_F)

    @pytest.mark.parametrize("split", [True, False])
    @pytest.mark.parametrize("with_ip", [False, True])
    def test_cost_balance_closes(self, with_ip, split):
        eco, _ = _run_steam_generator(with_ip, split)
        residual, balanced = eco.check_cost_balance(tol=1e-6)["SG"]
        assert balanced, f"residual={residual}"

    @pytest.mark.parametrize("with_ip", [False, True])
    def test_the_drain_is_priced_like_the_high_pressure_steam(self, with_ip):
        eco, _ = _run_steam_generator(with_ip)
        steam, drain = eco.connections["hp"], eco.connections["drain"]
        for label in ("T", "M"):
            assert drain[f"c_{label}"] == pytest.approx(steam[f"c_{label}"])

    def test_both_steam_outlets_cost_the_same(self):
        eco, _ = _run_steam_generator(with_ip=True)
        assert eco.connections["ip"]["c_T"] == pytest.approx(eco.connections["hp"]["c_T"])

    def test_the_heat_pays_for_the_product(self):
        eco, sg = _run_steam_generator()
        assert pytest.approx(eco.connections["Q"]["C_TOT"]) == sg.C_F
        assert np.isfinite(sg.c_P) and np.isfinite(sg.r) and np.isfinite(sg.f)

    def test_a_steam_generator_without_drain_is_analysed(self):
        conns = _sg_connections(False)
        del conns["drain"]
        ean = ExergyAnalysis(
            {"SteamGenerator": {"SG": {"name": "SG", "type": "SteamGenerator"}}}, conns, 298.15, 101325
        )
        ean.analyse(E_F={"inputs": ["Q"], "outputs": []}, E_P={"inputs": ["hp"], "outputs": ["fw"]})
        assert ean.components["SG"]._streams()["drain"] is None

    def test_the_drain_and_the_heat_are_found_on_any_connector(self):
        """EBSILON maps the heat to connector 2 and the drain to outlet 3."""
        conns = _sg_connections(False)
        conns["drain"]["source_connector"] = 3
        ean = ExergyAnalysis(
            {"SteamGenerator": {"SG": {"name": "SG", "type": "SteamGenerator"}}}, conns, 298.15, 101325
        )
        ean.analyse(E_F={"inputs": ["Q"], "outputs": []}, E_P={"inputs": ["hp"], "outputs": ["fw"]})
        streams = ean.components["SG"]._streams()
        assert streams["drain"] is ean.connections["drain"]
        assert streams["heat"] is ean.connections["Q"]


def test_a_component_without_a_cost_balance_rejects_an_investment_cost():
    """A power bus or a splitter carries no cost, so a cost given for it would disappear."""
    costs = dict(PARABOLIC_COSTS, SHAFT_Z=250.0)
    with pytest.raises(ValueError, match="'SHAFT' has no cost balance"):
        _run_solar_with("parabolic_tespy", costs)


# =============================================================================
# The same plant, modelled in two simulators
# =============================================================================

# The throttle sits in front of the deaerator. EBSILON lets its deaerator drop the pressure of the
# drain internally and reports 20 bar behind the throttle, while the TESPy merge equalises the
# pressures of its inlets, so the two throttles do not expand over the same pressure difference.
CROSS_SIMULATOR_EXCEPTIONS = {"THR"}


def _exergoeconomic_indicators(model):
    """The exergoeconomic results of every component of one of the parabolic trough models."""
    example = os.path.join(os.path.dirname(__file__), "../examples/exergy_analysis/solar_thermal", model)
    namespace = {}
    with open(example + ".py", encoding="utf-8") as script:
        exec(re.search(r"all_costs = \{.*?\n\}", script.read(), re.S).group(), namespace)  # noqa: S102
    eco = _run_solar_with(model, namespace["all_costs"])
    return {
        name: {key: getattr(comp, key, None) for key in ("C_F", "C_P", "C_D", "c_F", "c_P", "f", "r")}
        for name, comp in eco.components.items()
    }


def test_both_simulators_give_the_same_exergoeconomic_results():
    """The parabolic trough plant is modelled in EBSILON and in TESPy; costing it gives the same.

    This holds every part of the analysis together: the exergy of the streams, the auxiliary
    equations of every component and the scaling of the solar field, whose branches EBSILON models
    behind a header and TESPy as one collector carrying the whole flow.
    """
    ebsilon = _exergoeconomic_indicators("parabolic_ebs")
    tespy = _exergoeconomic_indicators("parabolic_tespy")

    shared = (set(ebsilon) & set(tespy)) - CROSS_SIMULATOR_EXCEPTIONS
    assert len(shared) >= 18, "the two models no longer share their components"

    for name in sorted(shared):
        for key, reference in ebsilon[name].items():
            value = tespy[name][key]
            if reference is None or not np.isfinite(reference) or reference == 0:
                continue
            assert value == pytest.approx(reference, rel=0.02), f"{name}.{key}: {value} against {reference}"


# =============================================================================
# Components that no example with costs contains
# =============================================================================


def _material(source, target, connector, m, e_T, e_M, T=450.0, h=2.0e6):
    """One material stream between a component and the system boundary."""
    return {
        "kind": "material",
        "source_component": source,
        "source_connector": connector if source else None,
        "target_component": target,
        "target_connector": connector if target else None,
        "T": T,
        "p": 1000000,
        "m": m,
        "h": h,
        "e_T": e_T,
        "e_M": e_M,
        "e_PH": e_T + e_M,
        "E_T": m * e_T,
        "E_M": m * e_M,
        "E_PH": m * (e_T + e_M),
        "E": m * (e_T + e_M),
    }


def _run_single_component(component_type, connections, costs, split_physical_exergy=True, attributes=None, **flows):
    """Cost a plant made of one component between boundary streams."""
    name = next(iter(costs)).removesuffix("_Z")
    components = {component_type: {name: {"name": name, "type": component_type, **(attributes or {})}}}
    ean = ExergyAnalysis(components, connections, 298.15, 101325, split_physical_exergy=split_physical_exergy)
    ean.analyse(**flows)
    eco = ExergoeconomicAnalysis(ean)
    eco.run(costs)
    return eco, eco.components[name]


def _flash_tank_connections():
    """A flash tank splitting a stream into a vapour and a liquid outlet."""
    return {
        "in": _material(None, "FT", 0, 10.0, 300000.0, 9000.0),
        "vap": _material("FT", None, 0, 3.0, 640000.0, 8800.0),
        "liq": _material("FT", None, 1, 7.0, 150000.0, 8800.0),
    }


class TestFlashTankExergoeconomics:
    """No example with costs contains a flash tank, so it is covered here."""

    @pytest.mark.parametrize("split", [True, False])
    def test_cost_balance_closes(self, split):
        eco, _ = _run_single_component(
            "FlashTank",
            _flash_tank_connections(),
            {"FT_Z": 12.0, "in_c": 5.0},
            split,
            E_F={"inputs": ["in"], "outputs": []},
            E_P={"inputs": ["vap", "liq"], "outputs": []},
        )
        residual, balanced = eco.check_cost_balance(tol=1e-9)["FT"]
        assert balanced, f"residual={residual}"

    @pytest.mark.parametrize("split", [True, False])
    def test_fuel_and_product_are_cost_rates(self, split):
        """C_F and C_P sum the cost variables of the streams, not their specific costs."""
        eco, tank = _run_single_component(
            "FlashTank",
            _flash_tank_connections(),
            {"FT_Z": 12.0, "in_c": 5.0},
            split,
            E_F={"inputs": ["in"], "outputs": []},
            E_P={"inputs": ["vap", "liq"], "outputs": []},
        )
        con = eco.connections
        phys = "C_T" if split else "C_PH"
        C_F = con["in"][phys]
        if split:  # the decrease of mechanical exergy is fuel
            C_F += con["in"]["C_M"] - con["vap"]["C_M"] - con["liq"]["C_M"]
        assert pytest.approx(C_F) == tank.C_F
        assert pytest.approx(con["vap"][phys] + con["liq"][phys]) == tank.C_P
        assert pytest.approx(tank.C_F + tank.Z_costs) == tank.C_P
        # the exergy destruction is the full physical exergy balance
        E_in = con["in"]["E_PH"]
        assert pytest.approx(E_in - con["vap"]["E_PH"] - con["liq"]["E_PH"]) == tank.E_D

    def test_both_outlets_leave_at_the_same_specific_cost(self):
        eco, _ = _run_single_component(
            "FlashTank",
            _flash_tank_connections(),
            {"FT_Z": 12.0, "in_c": 5.0},
            True,
            E_F={"inputs": ["in"], "outputs": []},
            E_P={"inputs": ["vap", "liq"], "outputs": []},
        )
        assert eco.connections["vap"]["c_T"] == pytest.approx(eco.connections["liq"]["c_T"])
        assert eco.connections["vap"]["c_M"] == pytest.approx(eco.connections["in"]["c_M"])


def _water_stream(source, target, connector, m, T=None, h=None, p=5e5, T0=298.15, p0=101325.0):
    """A water stream at T or h, with its thermal and mechanical exergy from CoolProp."""
    if h is None:
        h = CP.PropsSI("H", "T", T, "P", p, "water")
    T = CP.PropsSI("T", "H", h, "P", p, "water")
    s = CP.PropsSI("S", "H", h, "P", p, "water")
    h_p, s_p = (CP.PropsSI(prop, "T", T0, "P", p, "water") for prop in ("H", "S"))
    h_0, s_0 = (CP.PropsSI(prop, "T", T0, "P", p0, "water") for prop in ("H", "S"))
    e_T = h - h_p - T0 * (s - s_p)
    e_M = h_p - h_0 - T0 * (s_p - s_0)
    return {**_material(source, target, connector, m, e_T, e_M, T=T, h=h), "p": p}


def _water_mixing_connections(T_cold=330.0):
    """10 kg/s of water at T_cold mixed with 4 kg/s at 420 K, all at 5 bar."""
    cold = _water_stream(None, "MIX", 0, 10.0, T=T_cold)
    hot = _water_stream(None, "MIX", 1, 4.0, T=420.0)
    h_out = (cold["m"] * cold["h"] + hot["m"] * hot["h"]) / (cold["m"] + hot["m"])
    return {"cold": cold, "hot": hot, "out": _water_stream("MIX", None, 0, 14.0, h=h_out)}


class TestMixingExergoeconomics:
    """A mixer and a deaerator, whose fuel is the exergy the hot inlet gives up."""

    @staticmethod
    def _run(component_type, split, T_cold=330.0):
        _, unit = _run_single_component(
            component_type,
            _water_mixing_connections(T_cold),
            {"MIX_Z": 0.5, "cold_c": 5.0, "hot_c": 20.0},
            split,
            E_F={"inputs": ["cold", "hot"], "outputs": []},
            E_P={"inputs": ["out"], "outputs": []},
        )
        return unit

    @pytest.mark.parametrize("component_type", ["Mixer", "Deaerator"])
    def test_fuel_is_charged_at_the_cost_of_the_hot_inlet(self, component_type):
        """At equal pressures the fuel is the thermal exergy of the hot inlet, at the cost of that inlet."""
        unit = self._run(component_type, split=True)
        assert unit.c_F == pytest.approx(20.0e-9, rel=1e-6)

    @pytest.mark.parametrize("component_type", ["Mixer", "Deaerator"])
    def test_a_cold_inlet_below_ambient_gives_up_all_its_thermal_exergy(self, component_type):
        """Below T0 the cold inlet adds its whole thermal exergy, at its own cost, to the fuel."""
        unit = self._run(component_type, split=True, T_cold=280.0)
        streams = _water_mixing_connections(280.0)
        cold, hot, out = streams["cold"], streams["hot"], streams["out"]
        C_F = 5.0e-9 * cold["E_T"] + 20.0e-9 * hot["m"] * (hot["e_T"] - out["e_T"])
        assert pytest.approx(C_F) == unit.C_F

    @pytest.mark.parametrize("component_type", ["Mixer", "Deaerator"])
    def test_split_and_unsplit_give_the_same_fuel_cost(self, component_type):
        """At equal pressures both modes charge the exergy the hot inlet gives up at the cost of that inlet."""
        split = self._run(component_type, split=True)
        unsplit = self._run(component_type, split=False)
        assert pytest.approx(unsplit.E_F) == split.E_F
        assert unsplit.c_F == pytest.approx(20.0e-9, rel=1e-6)
        for key in ("c_F", "c_P", "r", "f"):
            assert getattr(split, key) == pytest.approx(getattr(unsplit, key), rel=1e-6), key

    @pytest.mark.parametrize("component_type", ["Mixer", "Deaerator"])
    def test_unsplit_fuel_cost_does_not_depend_on_the_investment(self, component_type):
        """The exergy left in the outlet is valued at the inlet's cost, which does not contain Z."""
        _, unit = _run_single_component(
            component_type,
            _water_mixing_connections(),
            {"MIX_Z": 80.0, "cold_c": 5.0, "hot_c": 20.0},
            False,
            E_F={"inputs": ["cold", "hot"], "outputs": []},
            E_P={"inputs": ["out"], "outputs": []},
        )
        assert unit.c_F == pytest.approx(20.0e-9, rel=1e-6)


def _run_ccpp_with_chemical_exergy(split):
    """CCPP example with chemical exergy and generic costs, whose water-steam cycle is closed."""
    path = os.path.abspath(os.path.join(os.path.dirname(__file__), "../examples/exergy_analysis/ccpp/ccpp_tespy.json"))
    ean = ExergyAnalysis.from_json(path, chemExLib="Ahrendts", split_physical_exergy=split)
    ean.analyse(
        E_F={"inputs": ["1", "3"], "outputs": []},
        E_P={"inputs": ["e15", "h1"], "outputs": []},
        E_L={"inputs": ["8", "15"], "outputs": ["14"]},
    )
    names = set(ean.components)
    costs = {
        f"{name}_Z": 5.0
        for name, comp in ean.components.items()
        if type(comp).__name__ not in ("CycleCloser", "PowerBus", "Splitter")
    }
    for name, conn in ean.connections.items():
        if conn["kind"] != "power" and conn["source_component"] not in names and conn["target_component"] in names:
            costs[f"{name}_c"] = 0.0 if name in ("1", "14") else 10.0
    eco = ExergoeconomicAnalysis(ean)
    eco.run(costs)
    return eco


@pytest.mark.parametrize("split", [True, False])
def test_the_chemical_cost_of_a_closed_cycle_is_zero(split):
    """Without the cycle closer setting it, the chemical cost of the closed cycle is undetermined."""
    eco = _run_ccpp_with_chemical_exergy(split)
    closer = next(comp for comp in eco.components.values() if isinstance(comp, CycleCloser))
    assert closer.closed_cycle
    cycle = [
        name
        for name, conn in eco.connections.items()
        if closer.name in (conn["source_component"], conn["target_component"])
    ]
    assert cycle
    for name in cycle:
        assert eco.connections[name]["E_CH"] > 0
        assert eco.connections[name]["C_CH"] == pytest.approx(0.0, abs=1e-9), name


def _cycle_with_make_up():
    """A water-steam cycle that takes in make-up water and gives off blowdown.

    Cycle closer, pump, mixer (make-up), boiler, turbine, condenser, splitter (blowdown), back to
    the cycle closer. States of water from CoolProp, 10 kg/s in the cycle and 0.5 kg/s of make-up.
    """
    # T, p, h, e_T, e_M
    liquid = (375.0, 1.2e5, 426981.0, 35565.0, 19.0)
    pumped = (375.51, 40e5, 432045.0, 35936.0, 3907.0)
    make_up = (300.0, 40e5, 116239.0, 24.0, 3907.0)
    mixed = (371.94, 40e5, 417007.0, 32895.0, 3907.0)
    live_steam = (773.15, 40e5, 3446022.0, 1332141.0, 3907.0)
    exhaust = (401.46, 1.2e5, 2731487.0, 523154.0, 19.0)

    def water(source, target, connector, m, state):
        T, p, h, e_T, e_M = state
        conn = _material(source, target, connector, m, e_T, e_M, T=T, h=h)
        conn.update(p=p, e_CH=2500.0, E_CH=m * 2500.0, E=conn["E"] + m * 2500.0)
        return conn

    def energy(kind, source, target, value):
        return {
            "kind": kind,
            "source_component": source,
            "source_connector": 1 if source else None,
            "target_component": target,
            "target_connector": 1 if target else None,
            "E": value,
            "energy_flow": value,
        }

    return {
        "1": water("CC", "P", 0, 10.0, liquid),
        "2": water("P", "MX", 0, 10.0, pumped),
        "mu": water(None, "MX", 1, 0.5, make_up),
        "3": water("MX", "B", 0, 10.5, mixed),
        "4": water("B", "T", 0, 10.5, live_steam),
        "5": water("T", "C", 0, 10.5, exhaust),
        "6": water("C", "SP", 0, 10.5, liquid),
        "7": water("SP", "CC", 0, 10.0, liquid),
        "bd": water("SP", None, 1, 0.5, liquid),
        "W_P": energy("power", None, "P", 50640.0),
        "W_T": energy("power", "T", None, 7502617.5),
        "Q_B": energy("heat", None, "B", 31804657.5),
        "Q_C": energy("heat", "C", None, 24197313.0),
    }


@pytest.mark.parametrize("split", [True, False])
def test_the_make_up_water_sets_the_chemical_cost_of_an_open_cycle(split, caplog):
    """Pinning the chemical cost at the cycle closer would remove the cost of the make-up water."""
    components = {
        "CycleCloser": {"CC": {"name": "CC"}},
        "Pump": {"P": {"name": "P"}},
        "Mixer": {"MX": {"name": "MX"}},
        "SimpleHeatExchanger": {"B": {"name": "B", "T_hot": 1000.0}, "C": {"name": "C", "T_cold": 350.0}},
        "Turbine": {"T": {"name": "T"}},
        "Splitter": {"SP": {"name": "SP"}},
    }
    ean = ExergyAnalysis(components, _cycle_with_make_up(), 298.15, 101325, split_physical_exergy=split)
    ean.analyse(
        E_F={"inputs": ["Q_B", "mu", "W_P"], "outputs": []},
        E_P={"inputs": ["W_T", "Q_C"], "outputs": []},
        E_L={"inputs": ["bd"], "outputs": []},
    )
    eco = ExergoeconomicAnalysis(ean)
    costs = {"P_Z": 2.0, "MX_Z": 1.0, "B_Z": 50.0, "T_Z": 30.0, "C_Z": 10.0}
    with caplog.at_level(logging.WARNING):
        eco.run({**costs, "mu_c": 10.0, "Q_B_c": 5.0, "W_P_c": 20.0})

    assert not eco.components["CC"].closed_cycle
    # The cost balance of every component is checked during the run
    assert "not fulfilled" not in caplog.text
    assert eco.system_costs["C_P"] == pytest.approx(eco.system_costs["C_F"] + eco.system_costs["Z"])
    # The chemical exergy of the water is the same everywhere, so it keeps the cost of the make-up water
    for name in ("1", "2", "3", "4", "5", "6", "7", "bd"):
        assert eco.connections[name]["c_CH"] == pytest.approx(10.0e-9), name  # 10 EUR/GJ in EUR/J


def _simple_heat_exchanger_connections(releasing):
    """A simple heat exchanger that either releases its heat or takes it in.

    Releasing, the heat is the product of the component and leaves it; taking it in, the heat is the
    fuel and the physical exergy the stream gains is the product.
    """
    if releasing:
        streams = {
            "in": _material(None, "SHE", 0, 10.0, 400000.0, 9000.0, T=600.0, h=3.4e6),
            "out": _material("SHE", None, 0, 10.0, 150000.0, 8500.0, T=400.0, h=3.0e6),
        }
        heat = {"source_component": "SHE", "source_connector": 999, "target_component": None, "target_connector": None}
        # The heat leaves at a lower temperature than the stream carries it, so the unit destroys exergy.
        heat["E"] = 0.8 * (streams["in"]["E_PH"] - streams["out"]["E_PH"])
    else:
        streams = {
            "in": _material(None, "SHE", 0, 10.0, 150000.0, 9000.0, T=400.0, h=3.0e6),
            "out": _material("SHE", None, 0, 10.0, 400000.0, 8500.0, T=600.0, h=3.4e6),
        }
        heat = {"source_component": None, "source_connector": None, "target_component": "SHE", "target_connector": 999}
        heat["E"] = (streams["out"]["E_PH"] - streams["in"]["E_PH"]) / 0.8
    heat.update(kind="heat", energy_flow=abs(streams["out"]["h"] - streams["in"]["h"]) * 10.0)
    streams["Q"] = heat
    return streams


class TestSimpleHeatExchangerExergoeconomics:
    """The simple heat exchanger appears in the CCPP example, which has no costs."""

    @pytest.mark.parametrize("split", [True, False])
    def test_releasing_heat_the_cost_balance_closes(self, split):
        eco, unit = _run_single_component(
            "SimpleHeatExchanger",
            _simple_heat_exchanger_connections(releasing=True),
            {"SHE_Z": 20.0, "in_c": 6.0},
            split,
            E_F={"inputs": ["in"], "outputs": ["out"]},
            E_P={"inputs": ["Q"], "outputs": []},
        )
        residual, balanced = eco.check_cost_balance(tol=1e-9)["SHE"]
        assert balanced, f"residual={residual}"
        # The heat is the product, so it carries the cost the stream gives up plus the investment.
        assert eco.connections["Q"]["C_TOT"] == pytest.approx(unit.C_F + unit.Z_costs)

    @pytest.mark.parametrize("split", [True, False])
    def test_releasing_heat_the_product_cost_is_the_cost_of_the_heat(self, split):
        eco, unit = _run_single_component(
            "SimpleHeatExchanger",
            _simple_heat_exchanger_connections(releasing=True),
            {"SHE_Z": 20.0, "in_c": 6.0},
            split,
            E_F={"inputs": ["in"], "outputs": ["out"]},
            E_P={"inputs": ["Q"], "outputs": []},
        )
        assert pytest.approx(eco.connections["Q"]["C_TOT"]) == unit.C_P
        assert pytest.approx(unit.C_F + unit.Z_costs) == unit.C_P
        assert unit.c_P > unit.c_F > 0
        assert unit.r > 0

    @pytest.mark.parametrize("split", [True, False])
    def test_absorbing_heat_the_cost_balance_closes(self, split):
        eco, _ = _run_single_component(
            "SimpleHeatExchanger",
            _simple_heat_exchanger_connections(releasing=False),
            {"SHE_Z": 20.0, "in_c": 6.0, "Q_c": 4.0},
            split,
            E_F={"inputs": ["Q"], "outputs": []},
            E_P={"inputs": ["out"], "outputs": ["in"]},
        )
        residual, balanced = eco.check_cost_balance(tol=1e-9)["SHE"]
        assert balanced, f"residual={residual}"

    @pytest.mark.parametrize("split", [True, False])
    def test_absorbing_heat_the_fuel_cost_is_the_cost_of_the_heat(self, split):
        eco, unit = _run_single_component(
            "SimpleHeatExchanger",
            _simple_heat_exchanger_connections(releasing=False),
            {"SHE_Z": 20.0, "in_c": 6.0, "Q_c": 4.0},
            split,
            E_F={"inputs": ["Q"], "outputs": []},
            E_P={"inputs": ["out"], "outputs": ["in"]},
        )
        assert pytest.approx(eco.connections["Q"]["C_TOT"]) == unit.C_F
        # the investment lies between fuel and product, not inside the fuel
        assert pytest.approx(unit.C_F + unit.Z_costs) == unit.C_P
        assert unit.r > 0

    @pytest.mark.parametrize("split", [True, False])
    def test_releasing_heat_without_a_heat_connection_solves(self, split):
        """Without a heat stream the outlet is priced by the cost balance alone (no extra row)."""
        streams = _simple_heat_exchanger_connections(releasing=True)
        del streams["Q"]
        eco, unit = _run_single_component(
            "SimpleHeatExchanger",
            streams,
            {"SHE_Z": 20.0, "in_c": 6.0},
            split,
            E_F={"inputs": ["in"], "outputs": []},
            E_P={"inputs": ["out"], "outputs": []},
        )
        residual, balanced = eco.check_cost_balance(tol=1e-9)["SHE"]
        assert balanced, f"residual={residual}"
        C_in = sum(eco.connections["in"][f"C_{x}"] for x in (["T", "M"] if split else ["PH"]))
        C_out = sum(eco.connections["out"][f"C_{x}"] for x in (["T", "M"] if split else ["PH"]))
        assert pytest.approx(C_in + unit.Z_costs) == C_out

    def test_the_mechanical_exergy_passes_through_at_its_own_cost(self):
        eco, _ = _run_single_component(
            "SimpleHeatExchanger",
            _simple_heat_exchanger_connections(releasing=True),
            {"SHE_Z": 20.0, "in_c": 6.0},
            True,
            E_F={"inputs": ["in"], "outputs": ["out"]},
            E_P={"inputs": ["Q"], "outputs": []},
        )
        assert eco.connections["out"]["c_M"] == pytest.approx(eco.connections["in"]["c_M"])
        # Releasing heat above the ambient temperature, the thermal exergy follows the F-principle.
        assert eco.connections["out"]["c_T"] == pytest.approx(eco.connections["in"]["c_T"])


def _cold_stream_connections(case, split=True, heat=True):
    """A simple heat exchanger below or across the ambient temperature of 298.15 K.

    ``"evaporator"``: heat taken in below T0, its exergy leaves (product). ``"chiller"``: heat
    given off below T0, its exergy enters (fuel). ``"crossing"``: a stream cooled across T0.
    """
    if case == "evaporator":
        inlet = _material(None, "SHE", 0, 1.0, 3000.0, 900.0, T=270.0, h=1.0e5)
        outlet = _material("SHE", None, 0, 1.0, 1000.0, 850.0, T=285.0, h=1.5e5)
    elif case == "chiller":
        inlet = _material(None, "SHE", 0, 1.0, 1000.0, 900.0, T=285.0, h=1.5e5)
        outlet = _material("SHE", None, 0, 1.0, 3000.0, 850.0, T=270.0, h=1.0e5)
    else:
        inlet = _material(None, "SHE", 0, 1.0, 400.0, 900.0, T=310.0, h=1.8e5)
        outlet = _material("SHE", None, 0, 1.0, 1500.0, 850.0, T=280.0, h=1.2e5)
    streams = {"in": inlet, "out": outlet}
    if heat:
        Q = outlet["h"] - inlet["h"]
        key = "E_T" if split else "E_PH"
        ends = (None, "SHE") if Q > 0 else ("SHE", None)
        streams["Q"] = {
            "kind": "heat",
            "source_component": ends[0],
            "source_connector": 999 if ends[0] else None,
            "target_component": ends[1],
            "target_connector": 999 if ends[1] else None,
            "energy_flow": abs(Q),
            "E": abs(outlet[key] - inlet[key]),
        }
    return streams


class TestSimpleHeatExchangerBelowAmbient:
    """Below T0 the exergy of heat flows against the heat, and so does its cost."""

    @pytest.mark.parametrize("split", [True, False])
    def test_heat_taken_in_below_ambient_is_the_product(self, split, caplog):
        """An evaporator: the heat enters, its exergy leaves, so no cost is needed and the unit prices it."""
        with caplog.at_level(logging.WARNING):
            eco, unit = _run_single_component(
                "SimpleHeatExchanger",
                _cold_stream_connections("evaporator", split),
                {"SHE_Z": 5.0, "in_c": 10.0},
                split,
                E_F={"inputs": ["in"], "outputs": ["out"]},
                E_P={"inputs": ["Q"], "outputs": []},
            )
        assert "flows against the heat" in caplog.text
        assert eco.check_cost_balance(tol=1e-9)["SHE"][1]
        # The stream gives up the fuel at the cost it enters with, the heat carries the product.
        assert unit.c_F == pytest.approx(10.0e-9)
        assert eco.connections["Q"]["C_TOT"] == pytest.approx(unit.C_P)
        assert pytest.approx(unit.C_F + unit.Z_costs) == unit.C_P
        assert unit.f == pytest.approx(unit.Z_costs / (unit.Z_costs + unit.C_D))

    def test_a_cost_given_for_heat_whose_exergy_leaves_is_not_used(self, caplog):
        with caplog.at_level(logging.WARNING):
            eco, unit = _run_single_component(
                "SimpleHeatExchanger",
                _cold_stream_connections("evaporator"),
                {"SHE_Z": 5.0, "in_c": 10.0, "Q_c": 99.0},
                E_F={"inputs": ["in"], "outputs": ["out"]},
                E_P={"inputs": ["Q"], "outputs": []},
            )
        assert "'Q' is not used" in caplog.text
        assert pytest.approx(unit.C_F + unit.Z_costs) == eco.connections["Q"]["C_TOT"]

    @pytest.mark.parametrize("split", [True, False])
    def test_heat_given_off_below_ambient_is_a_fuel_with_a_known_cost(self, split):
        """A chiller cooling a cold stream further: the heat leaves, its exergy enters and needs a cost."""
        with pytest.raises(ValueError, match="'Q' is mandatory"):
            _run_single_component(
                "SimpleHeatExchanger",
                _cold_stream_connections("chiller", split),
                {"SHE_Z": 5.0, "in_c": 10.0},
                split,
                E_F={"inputs": ["Q"], "outputs": []},
                E_P={"inputs": ["out"], "outputs": ["in"]},
            )
        eco, unit = _run_single_component(
            "SimpleHeatExchanger",
            _cold_stream_connections("chiller", split),
            {"SHE_Z": 5.0, "in_c": 10.0, "Q_c": 30.0},
            split,
            E_F={"inputs": ["Q"], "outputs": []},
            E_P={"inputs": ["out"], "outputs": ["in"]},
        )
        assert eco.check_cost_balance(tol=1e-9)["SHE"][1]
        C_Q = 30.0e-9 * eco.connections["Q"]["E"]
        assert eco.connections["Q"]["C_TOT"] == pytest.approx(C_Q)
        # With split the pressure drop is fuel too, at the mechanical cost of the inlet.
        assert pytest.approx(C_Q + (10.0e-9 * 50.0 if split else 0.0)) == unit.C_F
        assert pytest.approx(unit.C_F + unit.Z_costs) == unit.C_P

    def test_cooling_across_ambient_takes_the_cold_from_the_heat(self):
        """Cooled across T0, the heat brings the cold exergy of the outlet: it is a fuel with a known cost."""
        eco, unit = _run_single_component(
            "SimpleHeatExchanger",
            _cold_stream_connections("crossing"),
            {"SHE_Z": 5.0, "in_c": 10.0, "Q_c": 30.0},
            E_F={"inputs": ["in", "Q"], "outputs": []},
            E_P={"inputs": ["out"], "outputs": []},
        )
        assert eco.check_cost_balance(tol=1e-9)["SHE"][1]
        inlet, outlet = eco.connections["in"], eco.connections["out"]
        assert pytest.approx(outlet["C_T"]) == unit.C_P
        assert pytest.approx(inlet["C_T"] + eco.connections["Q"]["C_TOT"] + inlet["C_M"] - outlet["C_M"]) == unit.C_F
        assert pytest.approx(unit.C_F + unit.Z_costs) == unit.C_P

    @pytest.mark.parametrize("case", ["evaporator", "crossing"])
    def test_without_heat_connection_the_heat_has_no_cost(self, case, caplog):
        with caplog.at_level(logging.WARNING):
            eco, unit = _run_single_component(
                "SimpleHeatExchanger",
                _cold_stream_connections(case, heat=False),
                {"SHE_Z": 5.0, "in_c": 10.0},
                E_F={"inputs": ["in"], "outputs": []},
                E_P={"inputs": ["out"], "outputs": []},
            )
        assert "has no heat connection" in caplog.text
        assert eco.check_cost_balance(tol=1e-9)["SHE"][1]
        assert pytest.approx(unit.C_F + unit.Z_costs) == unit.C_P
        if case == "evaporator":
            assert unit.c_F == pytest.approx(10.0e-9)


class TestSimpleHeatExchangerHeatTemperature:
    """The heat valued at the temperature of its source (T_hot) or its consumer (T_cold)."""

    T0 = 298.15

    @pytest.mark.parametrize("split", [True, False])
    def test_heat_released_to_a_consumer(self, split):
        streams = _simple_heat_exchanger_connections(releasing=True)
        Q = streams["Q"]["energy_flow"]
        eco, unit = _run_single_component(
            "SimpleHeatExchanger",
            streams,
            {"SHE_Z": 20.0, "in_c": 6.0},
            split,
            attributes={"T_cold": 350.0},
            E_F={"inputs": ["in"], "outputs": ["out"]},
            E_P={"inputs": ["Q"], "outputs": []},
        )
        assert pytest.approx(Q * (1 - self.T0 / 350.0)) == unit.E_P
        assert eco.connections["Q"]["E"] == pytest.approx(unit.E_P)
        assert pytest.approx(unit.E_F - unit.E_P) == unit.E_D
        residual, balanced = eco.check_cost_balance(tol=1e-9)["SHE"]
        assert balanced, f"residual={residual}"
        # The heat is the product, so its cost is the cost of the product.
        assert pytest.approx(eco.connections["Q"]["C_TOT"]) == unit.C_P

    @pytest.mark.parametrize("split", [True, False])
    def test_heat_taken_from_a_source(self, split):
        streams = _simple_heat_exchanger_connections(releasing=False)
        Q = streams["Q"]["energy_flow"]
        eco, unit = _run_single_component(
            "SimpleHeatExchanger",
            streams,
            {"SHE_Z": 20.0, "in_c": 6.0, "Q_c": 4.0},
            split,
            attributes={"T_hot": 900.0},
            E_F={"inputs": ["Q"], "outputs": []},
            E_P={"inputs": ["out"], "outputs": ["in"]},
        )
        assert pytest.approx(Q * (1 - self.T0 / 900.0)) == unit.E_F
        assert eco.connections["Q"]["E"] == pytest.approx(unit.E_F)
        # The loss of the heat transfer from the source is now destruction of the component.
        assert unit.E_D > 0
        residual, balanced = eco.check_cost_balance(tol=1e-9)["SHE"]
        assert balanced, f"residual={residual}"
        assert pytest.approx(eco.connections["Q"]["C_TOT"]) == unit.C_F

    def test_a_source_colder_than_the_stream_is_rejected(self):
        with pytest.raises(ValueError, match="hotter than the stream"):
            _run_single_component(
                "SimpleHeatExchanger",
                _simple_heat_exchanger_connections(releasing=False),
                {"SHE_Z": 20.0, "in_c": 6.0, "Q_c": 4.0},
                attributes={"T_hot": 500.0},
                E_F={"inputs": ["Q"], "outputs": []},
                E_P={"inputs": ["out"], "outputs": ["in"]},
            )

    def test_a_consumer_warmer_than_the_stream_is_rejected(self):
        with pytest.raises(ValueError, match="colder than the stream"):
            _run_single_component(
                "SimpleHeatExchanger",
                _simple_heat_exchanger_connections(releasing=True),
                {"SHE_Z": 20.0, "in_c": 6.0},
                attributes={"T_cold": 450.0},
                E_F={"inputs": ["in"], "outputs": ["out"]},
                E_P={"inputs": ["Q"], "outputs": []},
            )


class TestNetProductPairing:
    """The loss cost is split by net product exergy; a subtracted stream pairs with the product downstream."""

    @staticmethod
    def _plant(outputs):
        def conn(name, src, src_con, tgt, tgt_con, E, kind="material"):
            return {
                "name": name,
                "source_component": src,
                "source_connector": src_con,
                "target_component": tgt,
                "target_connector": tgt_con,
                "E": E,
                "kind": kind,
            }

        connections = {
            # feedwater 8 through the preheater PH and the evaporator EV to the steam 9, on side 1
            "8": conn("8", None, None, "PH", 1, 1.0),
            "8b": conn("8b", "PH", 1, "EV", 1, 3.0),
            "9": conn("9", "EV", 1, None, None, 13.0),
            # flue gas on side 0
            "6": conn("6", "GT", 0, "EV", 0, 20.0),
            "6b": conn("6b", "EV", 0, "PH", 0, 8.0),
            "7": conn("7", "PH", 0, None, None, 4.0),
            "E1": conn("E1", "GEN", 0, None, None, 30.0, kind="power"),
        }
        return SimpleNamespace(connections=connections, E_P_dict={"inputs": ["E1", "9"], "outputs": outputs})

    def test_feedwater_pairs_with_the_steam(self):
        fake = self._plant(["8"])
        net = ExergoeconomicAnalysis._net_product_exergy.__get__(fake)
        fake._downstream_products = ExergoeconomicAnalysis._downstream_products.__get__(fake)
        assert net() == {"E1": 30.0, "9": 12.0}

    def test_without_subtracted_streams_the_gross_exergy_counts(self):
        fake = self._plant([])
        fake._downstream_products = ExergoeconomicAnalysis._downstream_products.__get__(fake)
        assert ExergoeconomicAnalysis._net_product_exergy(fake) == {"E1": 30.0, "9": 13.0}

    def test_an_unpaired_stream_falls_back_to_gross_with_a_warning(self, caplog):
        fake = self._plant(["7"])  # the flue gas reaches no product
        fake._downstream_products = ExergoeconomicAnalysis._downstream_products.__get__(fake)
        assert ExergoeconomicAnalysis._net_product_exergy(fake) == {"E1": 30.0, "9": 13.0}
        assert "leads to 0 product streams" in caplog.text


def test_component_balances_hold_after_the_loss_cost_is_charged(exergoecon, valid_costs):
    """The share of the loss cost added to the products does not show up as a residual of their components."""
    exergoecon.run(valid_costs)
    assert all(ok for _, ok in exergoecon.check_cost_balance().values())


def test_a_negative_cost_of_fuel_warns(caplog):
    """Only a clearly negative cost of fuel warns, not round-off, a positive cost or a component without one."""
    components = {
        "MIX": SimpleNamespace(C_F=-6.85 / 3600, C_in=2800 / 3600),
        "HX": SimpleNamespace(C_F=10 / 3600, C_in=2800 / 3600),
        "ROUND": SimpleNamespace(C_F=-1e-10, C_in=2800 / 3600),
        "SPLIT": SimpleNamespace(C_F=np.nan),
        "CC": SimpleNamespace(),
    }
    fake = SimpleNamespace(exergy_analysis=SimpleNamespace(components=components), currency="EUR")
    with caplog.at_level(logging.WARNING):
        ExergoeconomicAnalysis._warn_negative_fuel_cost(fake)
    assert "Component 'MIX' has a negative cost of fuel, C_F = -6.85 EUR/h" in caplog.text
    assert caplog.text.count("negative cost of fuel") == 1


def test_a_plant_without_negative_fuel_costs_does_not_warn(exergoecon, valid_costs, caplog):
    with caplog.at_level(logging.WARNING):
        exergoecon.run(valid_costs)
    assert "negative cost of fuel" not in caplog.text
