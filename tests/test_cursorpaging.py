import pytest
import fullstack.cursorpaging as mod

CASES = [
    ("cpg_dedupe_key", (1,)),
    ("cpg_cursor_snapshot", (1,)),
    ("cpg_refresh_replace", (1,)),
    ("cpg_serial_request", (1,)),
    ("cpg_total_refresh", (1,)),
    ("cpg_boundary_guard", (1,)),
    ("load_cursorpaging", (1,)),
    ("build_cursorpaging", (1,)),
    ("render_cursorpaging", (1,)),
    ("validate_cursorpaging", (1,)),
    ("metrics_cursorpaging", (1,)),
    ("audit_cursorpaging", (1,)),
    ("fallback_cursorpaging", (1,)),
    ("determinism_cursorpaging", (1,)),
    ("replay_cursorpaging", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
