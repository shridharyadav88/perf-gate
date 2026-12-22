def build_input(n):
    f = lambda: 1
    f.arg = "x"
    f.value = 1
    return (["match", ["x" * n], [f for i in range(n)]], {})
