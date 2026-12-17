.. _api.source_tree:

source_tree
===========

Overview
--------

``source_tree`` traces the attributes of the elements of a package to the dataset
collections, datasets and raw data they are calculated from. The connections are
read from the code with the ``ast`` module and resolved against the imported
modules, so no data is loaded and nothing is downloaded.

An attribute uses the datasets and collections that its ``_set_<attribute>()``
method, the helper methods it calls and the functions of the package it calls
instantiate, together with the methods it calls on them and the conditions of the
``if`` statements around them. A collection method reads the keys of ``self.data``
that it takes with ``self.data["<key>"]``, ``self.data.get("<key>")`` or
``self.mark_used("<key>")``, and a collection takes its inputs from
``_get_data()``. Use constant keys where possible: for a key computed at run time,
the method is marked as possibly reading every input of the collection.

Use Cases
---------

- Show which datasets and sources an attribute depends on in the documentation.
- Find every element and collection that uses a dataset before changing it.

Examples
--------

.. code-block:: python

   from zen_creator import source_tree

   tree = source_tree(
       "zen_europe", repository="https://github.com/ZEN-universe/ZEN-europe"
   )
   uses = tree["elements"]["wind_onshore"]["attributes"]["capex_specific_conversion"]["uses"]

ZEN-europe walks this dictionary in its documentation to draw an interactive
diagram of the dataset structure.

.. rubric:: API Reference

.. autofunction:: zen_creator.source_tree
   :no-index:
