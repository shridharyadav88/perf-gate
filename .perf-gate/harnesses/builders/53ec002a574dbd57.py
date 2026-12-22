def build_input(n):
    provenance = {"schema_version": "1"}
    for i in range(n):
        provenance["k" + str(i)] = "x"
    return ([provenance, "x" * n], {})
