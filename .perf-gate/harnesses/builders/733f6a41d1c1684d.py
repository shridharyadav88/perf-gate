def build_input(n):
    touched = [(f"file_{i}", f"func_{i}") for i in range(n)]
    base_rows = [
        {
            "file": f"file_{i}",
            "function": f"func_{i}",
            "tier": "tier1",
            "empirical_big_o": "O(n)",
            "rank": i,
            "time_us": 100.0 + i * 10.0,
        }
        for i in range(n)
    ]
    current_rows = [
        {
            "file": f"file_{i}",
            "function": f"func_{i}",
            "tier": "tier1",
            "empirical_big_o": "O(n)",
            "rank": i,
            "time_us": 100.0 + i * 10.0,
        }
        for i in range(n)
    ]
    return (touched, base_rows, current_rows), {}
