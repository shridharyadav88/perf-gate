def build_input(n):
    files = [f"file_{i}.py" for i in range(n)]
    return (
        ("files",),
        {
            "files": files,
        },
    )
