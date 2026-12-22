def build_input(n):
    rows = [
        {
            "big_o_error": "" if i % 3 == 0 else "timeout",
            "line_profile_error": "" if i % 2 == 0 else "memory",
        }
        for i in range(n)
    ]
    return ([rows], {})
