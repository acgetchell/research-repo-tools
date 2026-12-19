"""Notebook cell fixtures used by notebook consumers."""


def code(source="value = 1\n", cell_id="calculate-value"):
    """Build a code cell with an explicit ID, empty outputs, and no execution count."""
    return {"cell_type": "code", "id": cell_id, "metadata": {}, "source": source, "outputs": [], "execution_count": None}
