def build_input(n):
    text = ("x\n" * n) + "@@ -1,1 +1,1 @@\n" + ("y\n" * n)
    return ([text], {})
