def build_input(n):
    rows = [
        {
            "file": f"file_{i % 10}.py",
            "function": f"func_{i % 20}",
            "complexity_rank": str((i % 5) + 2),
            "empirical_big_o": "O(n^2)",
            "big_o_error": "",
            "line_profile_error": "",
        }
        for i in range(n)
    ]
    return (rows,), {}
