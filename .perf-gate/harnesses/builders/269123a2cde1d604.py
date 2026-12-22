def build_input(n):
    host = "http://localhost:11434"
    model = "llama2"
    prompt = "x" * n
    timeout = 30.0
    temperature = 0.7
    return ([host, model, prompt, timeout], {"temperature": temperature})
