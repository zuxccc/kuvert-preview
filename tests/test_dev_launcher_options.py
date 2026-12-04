"""Exercise launcher expressions without reading private dev config or starting JVM."""

import ast
from pathlib import Path

SOURCE = Path("scripts/devtools/cli.py").read_text()


def test_jvm_ipv4_preserves_operator_options_and_heap():
    tree = ast.parse(SOURCE)
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    node = next(
        n
        for n in ast.walk(main)
        if isinstance(n, ast.Assign)
        and any(
            isinstance(t, ast.Subscript)
            and isinstance(t.value, ast.Name)
            and t.value.id == "env"
            and isinstance(t.slice, ast.Constant)
            and t.slice.value == "JAVA_OPTS_APPEND"
            for t in n.targets
        )
    )
    env = {"JAVA_OPTS_APPEND": "-Xmx512m -Djava.net.preferIPv4Stack=false", "JAVA_OPTS_KC_HEAP": "-Xms128m"}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<launcher>", "exec"), {"env": env})
    assert env["JAVA_OPTS_APPEND"].endswith("-Djava.net.preferIPv4Stack=true")
    assert env["JAVA_OPTS_APPEND"].startswith("-Xmx512m ")
    assert env["JAVA_OPTS_KC_HEAP"] == "-Xms128m"


def test_keycloak_version_uses_exact_line_with_optional_banner():
    tree = ast.parse(SOURCE)
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "distribution")
    condition = next(
        n.test
        for n in ast.walk(function)
        if isinstance(n, ast.If) and "version.stdout" in ast.unparse(n.test)
    )
    from types import SimpleNamespace

    for output, rejected in [
        ("JVM banner\nKeycloak 26.8.2\n", False),
        ("Keycloak 26.8.20\n", True),
        ("Keycloak 26.9.0\n", True),
    ]:
        assert (
            eval(
                compile(ast.Expression(condition), "<version>", "eval"),
                {"version": SimpleNamespace(stdout=output)},
            )
            is rejected
        )
