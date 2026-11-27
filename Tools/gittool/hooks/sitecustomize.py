# GitTool v4 Phase 1 Post-Mortem & Exception Hook
import sys
import os
import json
import traceback

def gt_excepthook(exc_type, exc_val, exc_tb):
    dump_target = os.environ.get("GITTOOL_CRASH_DUMP")
    if not dump_target:
        sys.__excepthook__(exc_type, exc_val, exc_tb)
        return

    frames = []
    tb = exc_tb
    while tb:
        f = tb.tb_frame
        co = f.f_code
        # Capture raw locals safely
        locs = {}
        for k, v in list(f.f_locals.items()):
            try:
                locs[k] = {"type": type(v).__name__, "val": repr(v)[:200]}
            except Exception:
                locs[k] = {"type": "unknown", "val": "<unrepresentable>"}

        frames.append({
            "file": co.co_filename,
            "line": tb.tb_lineno,
            "func": co.co_name,
            "firstlineno": co.co_firstlineno,
            "locals": locs
        })
        tb = tb.tb_next

    data = {
        "exc_type": getattr(exc_type, "__name__", "Exception"),
        "exc_val": str(exc_val),
        "frames": frames,
    }
    try:
        with open(dump_target, "w", encoding="utf-8") as out:
            json.dump(data, out)
    except Exception:
        pass

    sys.__excepthook__(exc_type, exc_val, exc_tb)

sys.excepthook = gt_excepthook
