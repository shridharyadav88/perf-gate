def build_input(n):
    baseline = [
        {
            "file": f"file_{i}.py",
            "function": f"func_{i}",
            "rank": i,
            "empirical_big_o": "O(n)",
        }
        for i in range(n)
    ]
    current = [
        {
            "file": f"file_{i}.py",
            "function": f"func_{i}",
            "rank": i + 1,
            "empirical_big_o": "O(n^2)",
        }
        for i in range(n)
    ]
    return (baseline, current), {}
