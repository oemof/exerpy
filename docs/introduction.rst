.. Keep this file in sync with README.rst.

#################################
ExerPy: Exergy Analysis in Python
#################################

ExerPy is a Python library and framework for automated exergy analysis of energy-conversion systems.
It is developed at the
`Chair of Energy Engineering and Climate Protection <https://www.tu.berlin/en/energietechnik>`__,
Institute of Energy Engineering, Technische Universität Berlin, and builds on the exergy analysis
originally developed in `TESPy <https://github.com/oemof/tespy>`__. It integrates seamlessly with
simulation tools such as Ebsilon Professional, Aspen Plus and TESPy. ExerPy helps engineers and researchers identify
inefficiencies and improve the performance of thermodynamic systems through automated workflows and
consistent data handling.

ExerPy accounts for both physical and chemical exergy, automates the exergy balances and analyses
individual components as well as entire processes. This shows where and why exergy is destroyed and
lost, which helps to improve efficiency, reduce costs and support sustainable energy use. On top of
the exergy analysis, an exergoeconomic analysis assigns costs to every stream and component.

This release has been tested with TESPy 0.11.3, Ebsilon Professional 18 and Aspen Plus 14.5.

ExerPy is part of the Open Energy Modelling Framework `oemof <https://oemof.org/>`_.

.. image:: /_static/images/logo_exerpy_big.svg
   :align: center
   :class: only-light

.. image:: /_static/images/logo_exerpy_big_dark.svg
   :align: center
   :class: only-dark

************
Key Features
************

- **Automated, User-friendly Analysis**: Little user input, automated exergy balances and fewer
  sources of human error.
- **Comprehensive Exergy Analysis**: Physical and chemical exergy, at the level of the components and
  of the whole system.
- **Exergoeconomic Analysis**: Cost rates of every stream and component, from purchased equipment
  costs that are known, scaled from a reference, computed with user-defined cost equations or estimated
  with the correlations of OpenPyTEA.
- **Flexible Integration**: Models from Ebsilon Professional, Aspen Plus, TESPy and user-defined JSON
  input; other software can be added based on user feedback.
- **Component Library**: Pre-built components for common energy system elements (turbines, heat
  exchangers, etc.).
- **Extensible Architecture**: A framework for implementing custom components and analysis methods.
- **Robust Data Handling**: Consistent fluid property models and automated data extraction from
  simulation tools.
- **Open Source**: MIT licensed, free for academic and commercial use.

***************
Getting Started
***************

============
Installation
============

You can install the latest version of ExerPy using pip:

.. code:: bash

    pip install exerpy

For complete installation instructions, see :ref:`Installation and setup <installation_and_setup_label>`.

===================
Quick Start Example
===================

The following examples show the basic workflow. For detailed tutorials and further examples, see the
:ref:`Example applications <examples_label>`.

Heat pump from JSON
-------------------

ExerPy includes the results of the TESPy model of the :ref:`heat pump example
<examples_heatpump_label>` as a JSON file. The following code loads them, defines fuel, product and
loss through the connections that cross the system boundary, and runs the analysis:

.. code:: python

    import os

    from exerpy import ExergyAnalysis
    from exerpy import __datapath__

    model_path = os.path.join(__datapath__, "examples", "heatpump.json")

    ean = ExergyAnalysis.from_json(model_path)

    fuel = {"inputs": ["e1"], "outputs": []}
    product = {"inputs": ["23"], "outputs": ["21"]}
    loss = {"inputs": ["13"], "outputs": ["11"]}

    ean.analyse(E_F=fuel, E_P=product, E_L=loss)
    ean.exergy_results()

Models from simulation software
-------------------------------

Models from TESPy, Aspen Plus and Ebsilon Professional are read directly from the simulation files
(Aspen Plus and Ebsilon Professional need a local installation on Windows), and the analysis then
continues as above:

.. code:: python

    from exerpy import ExergyAnalysis

    # TESPy: network export (JSON) or tespy Network object, ambient state in K and Pa
    ean = ExergyAnalysis.from_tespy("my_model.json", Tamb=288.15, pamb=101300)

    # Aspen Plus: backup file
    ean = ExergyAnalysis.from_aspen("my_model.bkp")

    # Ebsilon Professional: model file
    ean = ExergyAnalysis.from_ebsilon("my_model.ebs")

************
Contributing
************

Contributions are welcome, from bug reports and feature requests to code and documentation. The
:ref:`contribution guide <exerpy_development_what_label>` explains how to report issues, ask
questions and contribute to the development.

********
Citation
********

If you use ExerPy in your scientific work, please cite it to support its ongoing development. Use the
following BibTeX entry:

.. code::

    @software{ExerPy,
         author = {Tomasinelli, Sergio and Witte, Francesco and Müller, Robert},
         title = {{ExerPy}: Exergy Analysis in Python},
         note = {Conception and project direction: Prof. Dr.-Ing. Fontina Petrakopoulou},
         url = {https://github.com/oemof/exerpy},
         version = {0.2.2},
         year = {2026}
    }

*******
License
*******

.. include:: ../LICENSE
