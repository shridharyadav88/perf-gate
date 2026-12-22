def build_input(n):
    payload = {str(i): 0 for i in range(n)}
    return (["data:text/plain,{}", payload, 1.0], {})
