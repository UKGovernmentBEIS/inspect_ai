import builtins

from inspect_ai.util._sandbox.service import sandbox_service_script


def test_generated_client_annotations_are_lazy() -> None:
    """Defining the generated client must not subscript builtin collections.

    A sandbox may provide Python 3.8, where ``tuple[bool, Any]`` raises
    ``TypeError: 'type' object is not subscriptable`` at definition time.
    Keeping that return annotation as a string lets the client import on
    those images without changing what the helper returns.
    """
    script = sandbox_service_script("demo")

    legacy_builtins = dict(vars(builtins))
    # Python 3.8 evaluates annotations eagerly and its builtin types have no
    # __class_getitem__, so any unquoted builtin generic fails here.
    legacy_builtins["tuple"] = object()
    namespace: dict[str, object] = {"__builtins__": legacy_builtins}

    exec(compile(script, "demo_client.py", "exec"), namespace)

    assert "call_demo" in namespace
    assert "_read_demo_response" in namespace
