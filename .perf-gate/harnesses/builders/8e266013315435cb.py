def build_input(n):
    payload = {str(i): i for i in range(n)}
    return (["data:application/json,%7B%7D", payload, 5.0], {})
