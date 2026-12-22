def build_input(n):
    prompt = "x" * n
    return (["ollama", "model", prompt, 10.0], {"max_tokens": 100})
