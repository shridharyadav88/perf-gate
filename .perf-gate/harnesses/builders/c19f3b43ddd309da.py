def build_input(n):
    first = {
        "schema_version": "1",
        "tier": "default",
        **{f"key_{i}": f"value_{i}" for i in range(n)}
    }
    second = {
        "schema_version": "1",
        "tier": "default",
        **{f"key_{i}": f"value_{i}" for i in range(n)}
    }
    return ([first, second], {})
