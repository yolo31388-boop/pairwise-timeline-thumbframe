import pytest
import desktop.thumbframe as mod

CASES = [
    ("tmf_time_map", (1,)),
    ("tmf_scene_cut", (1,)),
    ("tmf_density_redraw", (1,)),
    ("tmf_request_merge", (1,)),
    ("tmf_clip_shift", (1,)),
    ("tmf_decode_queue", (1,)),
    ("load_thumbframe", (1,)),
    ("build_thumbframe", (1,)),
    ("render_thumbframe", (1,)),
    ("validate_thumbframe", (1,)),
    ("metrics_thumbframe", (1,)),
    ("audit_thumbframe", (1,)),
    ("fallback_thumbframe", (1,)),
    ("determinism_thumbframe", (1,)),
    ("replay_thumbframe", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
