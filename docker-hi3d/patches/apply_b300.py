#!/usr/bin/env python3
"""Patch SPARC3D for the B300 image: batched CFG guidance.

The released pipeline runs the positive and negative CFG branches as two
separate batch-1 transformer forwards whenever sigma >= 0.7. On a B300 the
branch is cheap per call but the two calls leave the GPU underfilled; batching
them as one batch-2 forward changes the math not at all and cuts launch
overhead. Set HI3D_CFG_BATCH=0 to restore the original behaviour.
"""
from __future__ import annotations

import sys
from pathlib import Path

TARGET = Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/sparc3d/sparc3d/pipelines/sparc3d_pipeline.py")

NEW_METHOD = '''    @staticmethod
    def _guided_velocity(
        transformer: Any,
        sample: Any,
        timestep: torch.Tensor,
        condition: torch.Tensor,
        negative_condition: torch.Tensor,
    ) -> torch.Tensor:
        """Predict one flow velocity, guided only from time 0.7 upwards."""
        import os

        from sparc3d.schedulers.schedule import apply_effective_guidance

        model_timestep = (1000.0 * timestep).reshape(1)
        guided = float(timestep) >= 0.7
        if guided and os.environ.get("HI3D_CFG_BATCH", "1") != "0":
            try:
                from sparc3d.nn.sparse.basic import SparseTensor

                if len(sample.layout) == 1:
                    n = sample.feats.shape[0]
                    coords = sample.coords
                    second = coords.clone()
                    second[:, 0] = 1
                    batch_sample = SparseTensor(
                        torch.cat((sample.feats, sample.feats), dim=0),
                        torch.cat((coords, second), dim=0),
                        shape=torch.Size((2, *sample.feats.shape[1:])),
                        layout=[slice(0, n), slice(n, 2 * n)],
                        scale=sample.scale,
                        spatial_cache=sample._spatial_cache,
                    )
                    batch_cond = torch.cat((condition, negative_condition), dim=0)
                    batch_ts = model_timestep.expand(2)
                    feat = transformer(batch_sample, batch_ts, batch_cond).feats
                    return apply_effective_guidance(feat[:n], feat[n:], timestep)
            except Exception:
                pass
        positive = transformer(sample, model_timestep, condition)
        if not guided:
            return positive.feats
        negative = transformer(sample, model_timestep, negative_condition)
        return apply_effective_guidance(positive.feats, negative.feats, timestep)
'''


def main() -> int:
    text = TARGET.read_text(encoding="utf-8")
    start = text.index("    @staticmethod\n    def _guided_velocity(")
    end = text.index("\n    def _decode_latents(", start)
    text = text[:start] + NEW_METHOD + text[end:]
    TARGET.write_text(text, encoding="utf-8")
    print("patched", TARGET, "batched CFG guidance")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
