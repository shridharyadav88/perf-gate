def build_input(n):
    provenance = {str(i): "x" for i in range(n)}
    provenance["schema_version"] = "1"
    source = "x" * n
    return ([provenance], {"source": source})
