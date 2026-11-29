"""`python -m qcp_demo.train` - fit and save the demo models from the repository's pilot dataset."""
import json

from .model import train

if __name__ == "__main__":
    meta = train()
    print(json.dumps({k: meta[k] for k in ("n_cases", "n_templates", "model_sha256", "runtime_ms_range")}, indent=2))
    for mode in ("sql_only", "sql_plan"):
        e = meta["evaluation"][mode]
        print(mode, "random5:", round(e["random_5fold"]["median_q"], 2), "leave-template-out:", round(e["leave_template_out_11fold"]["median_q"], 2),
              "p90:", round(e["leave_template_out_11fold"]["p90_q"], 2))
