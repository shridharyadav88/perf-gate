def build_input(n):
    rows = [
        {
            "complexity_rank": i % 10,
            "total_hotspot_time_us": i * 100,
            "rank": 0
        }
        for i in range(n)
    ]
    return (rows,), {}
