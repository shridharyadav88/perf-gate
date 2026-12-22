def build_input(n):
    original = "\n".join([f"line {i}" for i in range(n)])
    if n > 0:
        original += "\n"
    
    diff_lines = ["--- a/file", "+++ b/file", "@@ -1,{} +1,{} @@".format(n, n)]
    for i in range(n):
        diff_lines.append(f" line {i}")
    
    diff = "\n".join(diff_lines)
    
    return ([original, diff], {})
