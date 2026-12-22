def build_input(n):
    source_lines = ["line " + str(i) for i in range(n)]
    span = (1, 0, n, 0)
    return ([source_lines, span], {})
