def build_input(n):
    bt = "`" * 3
    text = ("a" * n) + "\n" + bt + "python\ndef build_input(n):\n    return ([], {})\n" + bt + "\n"
    return ([text], {})
