import numpy as np

from exerpy.components.component import Component
from exerpy.components.component import component_registry
from exerpy.components.component import set_equal_specific_cost
from exerpy.logger import logger


@component_registry
class Electrolyser(Component):
    r"""
    Class for exergy and exergoeconomic analysis of electrolysers.

    An electrolyser takes in electric power and splits water into hydrogen and oxygen. The class
    makes no assumption on the cell type: proton exchange membrane (PEM), alkaline (AEL) and solid
    oxide (SOEL) cells differ in which side the water enters, which stream carries the oxygen and
    whether a sweep gas, a lye or a cooling loop passes the cell, but each of them is a set of
    material streams entering and leaving, plus the power and possibly heat.

    The balance therefore looks at the exergy forms over all material streams together, not at
    cathode and anode. A form whose exergy rises from the inlets to the outlets, above all the
    chemical exergy of the hydrogen and oxygen formed, is product. A form whose exergy falls, such
    as the mechanical exergy lost with the pressure drop, is fuel, as are the power and the heat
    taken in. Heat given off is product.

    Connectors: material inlets and outlets from 0 upwards, power and heat after them on their side.

    Attributes
    ----------
    E_F : float
        Exergy fuel of the component :math:`\dot{E}_\mathrm{F}` in :math:`\mathrm{W}`.
    E_P : float
        Exergy product of the component :math:`\dot{E}_\mathrm{P}` in :math:`\mathrm{W}`.
    E_D : float
        Exergy destruction of the component :math:`\dot{E}_\mathrm{D}` in :math:`\mathrm{W}`.
    epsilon : float
        Exergetic efficiency of the component :math:`\varepsilon` in :math:`-`.
    product_forms : list of str
        Exergy forms whose exergy rises, the product of the electrolyser.
    """

    def __init__(self, **kwargs):
        self.dissipative = False
        super().__init__(**kwargs)

    @staticmethod
    def _is_material(stream):
        return stream.get("kind", "material") == "material"

    def _materials(self, side):
        return [s for s in side.values() if self._is_material(s)]

    def _energy(self, side):
        return [s for s in side.values() if s.get("kind") in ("power", "heat")]

    def _forms(self, split_physical_exergy, chemical_exergy_enabled=None):
        """Exergy forms of the material streams; the chemical one where all streams know it."""
        forms = ["T", "M"] if split_physical_exergy else ["PH"]
        streams = self._materials(self.inl) + self._materials(self.outl)
        if chemical_exergy_enabled is None:
            chemical_exergy_enabled = all(s.get("e_CH") is not None for s in streams)
        return [*forms, "CH"] if chemical_exergy_enabled else forms

    def _change(self, form):
        """Exergy of a form leaving with the material outlets minus the one entering with the inlets."""
        out = sum(s["m"] * s[f"e_{form}"] for s in self._materials(self.outl))
        return out - sum(s["m"] * s[f"e_{form}"] for s in self._materials(self.inl))

    def _cost_change(self, form):
        out = sum(s[f"C_{form}"] for s in self._materials(self.outl))
        return out - sum(s[f"C_{form}"] for s in self._materials(self.inl))

    def calc_exergy_balance(self, T0: float, p0: float, split_physical_exergy) -> None:
        r"""
        Compute the exergy balance of the electrolyser.

        With :math:`\Delta\dot{E}^{x}` the exergy of form :math:`x` leaving with all material outlets
        minus the one entering with all material inlets, and :math:`x` the thermal, mechanical and
        chemical exergy (with split physical exergy) or the physical and chemical exergy (without):

        .. math::

            \dot{E}_\mathrm{F} = \sum \dot{E}_\mathrm{in}^\mathrm{power,heat}
            + \sum_{x:\,\Delta\dot{E}^{x} < 0} \bigl|\Delta\dot{E}^{x}\bigr|
            \qquad
            \dot{E}_\mathrm{P} = \sum \dot{E}_\mathrm{out}^\mathrm{heat}
            + \sum_{x:\,\Delta\dot{E}^{x} > 0} \Delta\dot{E}^{x}

        Without chemical exergy the product misses the hydrogen formed, so the component warns.

        Parameters
        ----------
        T0 : float
            Ambient temperature in :math:`\mathrm{K}`.
        p0 : float
            Ambient pressure in :math:`\mathrm{Pa}`.
        split_physical_exergy : bool
            Flag indicating whether physical exergy is split into thermal and mechanical components.
        """
        if not self._materials(self.inl) or not self._materials(self.outl):
            raise ValueError(f"Electrolyser {self.name} requires at least one material inlet and outlet.")
        for stream in self._energy(self.inl) + self._energy(self.outl):
            if stream.get("E") is None:
                raise ValueError(f"Electrolyser {self.name}: the exergy of {stream.get('kind')} stream is unknown.")
        if not self._energy(self.inl):
            logger.warning(f"Electrolyser {self.name} takes in no power, so its fuel has no electric power.")
        heat_in = sum(s["E"] for s in self._energy(self.inl) if s.get("kind") == "heat")
        heat_out = sum(s["E"] for s in self._energy(self.outl) if s.get("kind") == "heat")
        if heat_in or heat_out:
            logger.warning(
                f"Electrolyser {self.name} exchanges heat besides its electric power: the exergy of the heat taken in "
                f"({heat_in / 1e6:.3f} MW) is fuel, the one given off ({heat_out / 1e6:.3f} MW) product."
            )

        forms = self._forms(split_physical_exergy)
        if "CH" not in forms:
            logger.warning(f"Electrolyser {self.name}: without chemical exergy its product misses the hydrogen formed.")
        changes = {form: self._change(form) for form in forms}
        self.product_forms = [form for form, change in changes.items() if change > 0]
        self.E_F = sum(s["E"] for s in self._energy(self.inl)) - sum(
            change for form, change in changes.items() if form not in self.product_forms
        )
        self.E_P = sum(s["E"] for s in self._energy(self.outl)) + sum(changes[form] for form in self.product_forms)
        self.E_D = self.E_F - self.E_P
        self.epsilon = self.calc_epsilon()

        logger.info(
            f"Exergy balance of Electrolyser {self.name} calculated: "
            f"E_F = {self.E_F:.2f} W, E_P = {self.E_P:.2f} W, E_D = {self.E_D:.2f} W, "
            f"Efficiency = {self.epsilon:.2%}"
        )

    def aux_eqs(self, A, b, counter, T0, equations, chemical_exergy_enabled, split_physical_exergy=True):
        r"""
        Auxiliary equations for the electrolyser.

        A form of fuel only passes through, so each outlet carries its exergy at the average specific
        cost of the inlets (F-principle):

        .. math::

            \frac{\dot{C}^{x}_{\mathrm{out},j}}{\dot{E}^{x}_{\mathrm{out},j}}
            = \frac{\sum_{i}\dot{C}^{x}_{\mathrm{in},i}}{\sum_{i}\dot{E}^{x}_{\mathrm{in},i}}

        Every unit of product exergy costs the same (P-principle): the outlets carry a form of
        product at one specific cost, the rise of each form of product costs the same per unit of
        exergy as the rise of the first one, :math:`p`, and so does the heat given off:

        .. math::

            \frac{\dot{C}^{x}_{\mathrm{out},1}}{\dot{E}^{x}_{\mathrm{out},1}}
            = \frac{\dot{C}^{x}_{\mathrm{out},j}}{\dot{E}^{x}_{\mathrm{out},j}}
            \qquad
            \frac{\Delta\dot{C}^{x}}{\Delta\dot{E}^{x}} = \frac{\Delta\dot{C}^{p}}{\Delta\dot{E}^{p}}
            \qquad
            \frac{\dot{C}_\mathrm{heat}}{\dot{E}_\mathrm{heat}} = \frac{\Delta\dot{C}^{p}}{\Delta\dot{E}^{p}}

        Without a form of product the heat streams given off share one specific cost.

        Parameters
        ----------
        A : numpy.ndarray
            The current cost matrix.
        b : numpy.ndarray
            The current right-hand-side vector.
        counter : int
            The current row index in the matrix.
        T0 : float
            Ambient temperature (not used).
        equations : dict
            Data structure for storing equation labels.
        chemical_exergy_enabled : bool
            Flag indicating whether chemical exergy is part of the cost variables.
        split_physical_exergy : bool, optional
            If True, a material stream carries a thermal and a mechanical cost, else a physical one.

        Returns
        -------
        tuple
            The updated cost matrix, right-hand-side vector, row index and equation labels.
        """
        inlets, outlets = self._materials(self.inl), self._materials(self.outl)
        changes = {form: self._change(form) for form in self._forms(split_physical_exergy, chemical_exergy_enabled)}
        product = [form for form, change in changes.items() if change > 0]

        def write(row_label, kind, objects):
            nonlocal counter
            b[counter] = 0.0
            equations[counter] = {"kind": kind, "objects": [self.name, *objects], "property": row_label}
            counter += 1

        def rise(row, form, sign):
            """Add sign * (cost rise of a form) / (its exergy rise) to a row."""
            for s in outlets:
                A[row, s["CostVar_index"][form]] += sign / changes[form]
            for s in inlets:
                A[row, s["CostVar_index"][form]] -= sign / changes[form]

        for form, change in changes.items():
            if form in product:
                for out in outlets[1:]:
                    set_equal_specific_cost(A, counter, outlets[0], out, form, ref_is_outlet=True)
                    write(f"c_{form}", "aux_p_rule", [outlets[0]["name"], out["name"]])
                continue
            E_in = sum(s[f"E_{form}"] for s in inlets)
            for out in outlets:
                if E_in != 0 and out[f"E_{form}"] != 0:
                    A[counter, out["CostVar_index"][form]] = 1 / out[f"E_{form}"]
                    for s in inlets:
                        A[counter, s["CostVar_index"][form]] = -1 / E_in
                else:
                    A[counter, out["CostVar_index"][form]] = 1
                write(f"c_{form}", "aux_f_rule", [out["name"]])

        for form in product[1:]:
            rise(counter, form, 1)
            rise(counter, product[0], -1)
            write(f"c_{form}", "aux_p_rule", [f"rise of {form}", f"rise of {product[0]}"])

        heat = self._energy(self.outl)
        for idx, stream in enumerate(heat):
            if product:
                if stream["E"] != 0:
                    A[counter, stream["CostVar_index"]["exergy"]] = 1 / stream["E"]
                    rise(counter, product[0], -1)
                else:
                    A[counter, stream["CostVar_index"]["exergy"]] = 1
            elif idx > 0:
                set_equal_specific_cost(A, counter, heat[0], stream, "exergy", ref_is_outlet=True)
            else:
                continue
            write("c_TOT", "aux_p_rule", [stream["name"]])

        return A, b, counter, equations

    def exergoeconomic_balance(self, T0, chemical_exergy_enabled=False, split_physical_exergy=True):
        r"""
        Perform the exergoeconomic cost balance of the electrolyser.

        The cost of fuel and product follows the exergy forms of :meth:`calc_exergy_balance`, with
        :math:`\Delta\dot{C}^{x}` the cost of form :math:`x` leaving with the outlets minus the one
        entering with the inlets:

        .. math::

            \dot{C}_\mathrm{F} = \sum \dot{C}_\mathrm{in}^\mathrm{power,heat}
            - \sum_{x:\,\Delta\dot{E}^{x} \le 0} \Delta\dot{C}^{x}
            \qquad
            \dot{C}_\mathrm{P} = \sum \dot{C}_\mathrm{out}^\mathrm{heat}
            + \sum_{x:\,\Delta\dot{E}^{x} > 0} \Delta\dot{C}^{x}

        Parameters
        ----------
        T0 : float
            Ambient temperature in :math:`\mathrm{K}`.
        chemical_exergy_enabled : bool, optional
            If True, chemical exergy is considered in the calculations.
        split_physical_exergy : bool, optional
            If True, a material stream carries a thermal and a mechanical cost, else a physical one.
        """
        forms = self._forms(split_physical_exergy, chemical_exergy_enabled)
        product = [form for form in forms if self._change(form) > 0]
        self.C_F = sum(s["C_TOT"] for s in self._energy(self.inl)) - sum(
            self._cost_change(form) for form in forms if form not in product
        )
        self.C_P = sum(s["C_TOT"] for s in self._energy(self.outl)) + sum(self._cost_change(form) for form in product)

        self.c_F = self.C_F / self.E_F if self.E_F else np.nan
        self.c_P = self.C_P / self.E_P if self.E_P else np.nan
        self.C_D = self.c_F * self.E_D
        self.r = (self.c_P - self.c_F) / self.c_F if self.c_F else np.nan
        self.f = self.Z_costs / (self.Z_costs + self.C_D) if (self.Z_costs + self.C_D) else np.nan
