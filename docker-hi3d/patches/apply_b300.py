#!/usr/bin/env python3
from __future__ import annotations

import sys
from pathlib import Path

TARGET = Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/sparc3d/sparc3d/pipelines/sparc3d_pipeline.py")
HUNYUAN = Path(sys.argv[2] if len(sys.argv) > 2 else "/opt/Hunyuan3D-2/hy3dgen/shapegen/pipelines.py")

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

FAST_LOAD_TRANSFORMER = '''def load_transformer(root: Path, artifact_name: str) -> Any:
    if artifact_name not in {"transformer_512", "transformer_1024"}:
        raise ValueError(f"unsupported transformer artifact {artifact_name!r}")
    import gc
    import os

    import torch
    from safetensors.torch import load_file
    from sparc3d.models.transformers import (
        Sparc3DTransformer,
        Sparc3DTransformerConfig,
    )

    artifact = root / artifact_name
    config = Sparc3DTransformerConfig.from_dict(_read_json(artifact / "config.json"))
    fast = os.environ.get("HI3D_FAST_LOAD", "1").strip().lower() not in {"0", "false", "no", "off"}
    offload = os.environ.get("HI3D_SEQUENTIAL_CPU_OFFLOAD", "0").strip().lower() in {"1", "true", "yes", "on"}
    if fast and not offload and torch.cuda.is_available():
        try:
            import builtins
            import threading

            lock = getattr(builtins, "_hi3d_meta_lock", None)
            if lock is None:
                lock = threading.RLock()
                setattr(builtins, "_hi3d_meta_lock", lock)
            state = load_file(str(artifact / "model.safetensors"), device="cpu")
            with lock:
                with torch.device("meta"):
                    model = Sparc3DTransformer(config)
                model.load_state_dict(state, strict=True, assign=True)
                for module in model.modules():
                    freqs = getattr(module, "freqs", None)
                    if freqs is not None and freqs.is_meta:
                        base = torch.arange(module.freq_dim, dtype=torch.float32) / module.freq_dim
                        module.register_buffer("freqs", (1.0 / (10000 ** base)).to("cuda"), persistent=False)
                leftovers = [
                    name
                    for name, tensor in list(model.named_parameters()) + list(model.named_buffers())
                    if tensor.device.type == "meta"
                ]
                if leftovers:
                    raise RuntimeError(f"meta tensors remain after loading: {leftovers[:4]}")
            del state
            return model.to("cuda").eval()
        except Exception:
            gc.collect()
            torch.cuda.empty_cache()
    model = Sparc3DTransformer(config)
    model.load_state_dict(
        load_file(str(artifact / "model.safetensors"), device="cpu"), strict=True
    )
    return model.to("cpu").eval()
'''

HUNYUAN_ANCHOR = '''        logger.info(f"Loading model from {ckpt_path}")

        if use_safetensors:
'''

HUNYUAN_FAST = '''        logger.info(f"Loading model from {ckpt_path}")

        if (
            use_safetensors
            and str(device).startswith("cuda")
            and torch.cuda.is_available()
            and os.environ.get("HI3D_FAST_LOAD", "1").strip().lower() not in {"0", "false", "no", "off"}
        ):
            try:
                import safetensors.torch

                cpu_ckpt = safetensors.torch.load_file(ckpt_path, device="cpu")
                parsed = {}
                for key, value in cpu_ckpt.items():
                    model_name = key.split(".")[0]
                    parsed.setdefault(model_name, {})[key[len(model_name) + 1:]] = value
                del cpu_ckpt
                if "model" not in parsed or "conditioner" not in parsed:
                    raise RuntimeError("checkpoint is missing model or conditioner weights")
                import builtins
                import threading

                lock = getattr(builtins, "_hi3d_meta_lock", None)
                if lock is None:
                    lock = threading.RLock()
                    setattr(builtins, "_hi3d_meta_lock", lock)
                with lock:
                    with torch.device("meta"):
                        model = instantiate_from_config(config["model"])
                        conditioner = instantiate_from_config(config["conditioner"])
                    model.load_state_dict(parsed["model"], strict=True, assign=True)
                    conditioner.load_state_dict(parsed["conditioner"], strict=True, assign=True)
                    leftovers = [
                        name
                        for module in (model, conditioner)
                        for name, tensor in list(module.named_parameters()) + list(module.named_buffers())
                        if tensor.device.type == "meta"
                    ]
                    if leftovers:
                        raise RuntimeError(f"meta tensors remain after loading: {leftovers[:4]}")
                    vae = instantiate_from_config(config["vae"])
                    vae.load_state_dict(parsed["vae"], strict=False)
                    image_processor = instantiate_from_config(config["image_processor"])
                    scheduler = instantiate_from_config(config["scheduler"])
                model_kwargs = dict(
                    vae=vae,
                    model=model,
                    scheduler=scheduler,
                    conditioner=conditioner,
                    image_processor=image_processor,
                    device=device,
                    dtype=dtype,
                )
                model_kwargs.update(kwargs)
                return cls(**model_kwargs)
            except Exception as exc:
                logger.warning(f"fast checkpoint load failed ({type(exc).__name__}: {exc}); using CPU load")
                try:
                    torch.cuda.empty_cache()
                except Exception:
                    pass

        if use_safetensors:
'''


def patch_cfg(text: str) -> str:
    start = text.index("    @staticmethod\n    def _guided_velocity(")
    end = text.index("\n    def _decode_latents(", start)
    return text[:start] + NEW_METHOD + text[end:]


def patch_loader(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    start = text.index("def load_transformer(")
    end = text.index("\n\ndef load_vae(", start)
    path.write_text(text[:start] + FAST_LOAD_TRANSFORMER + text[end:], encoding="utf-8")
    print("patched", path, "fast transformer loading")


def patch_conditioner(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    old_block = (
        "        self.dino = AutoModel.from_pretrained(str(dino_model_id), **load_kwargs).float()\n"
        "        self.clip = CLIPVisionModel.from_pretrained(\n"
        "            str(clip_model_id), **load_kwargs\n"
        "        ).float()"
    )
    new_block = (
        "        import builtins\n"
        "        import threading\n"
        "\n"
        "        lock = getattr(builtins, \"_hi3d_meta_lock\", None)\n"
        "        if lock is None:\n"
        "            lock = threading.RLock()\n"
        "            setattr(builtins, \"_hi3d_meta_lock\", lock)\n"
        "        with lock:\n"
        "            self.dino = AutoModel.from_pretrained(\n"
        "                str(dino_model_id), low_cpu_mem_usage=True, **load_kwargs\n"
        "            ).float()\n"
        "            self.clip = CLIPVisionModel.from_pretrained(\n"
        "                str(clip_model_id), low_cpu_mem_usage=True, **load_kwargs\n"
        "            ).float()"
    )
    if old_block in text:
        text = text.replace(old_block, new_block, 1)
    path.write_text(text, encoding="utf-8")
    print("patched", path, "low_cpu_mem_usage conditioner loading")


def patch_hunyuan(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    if "fast checkpoint load failed" in text:
        print("already patched", path)
        return
    if HUNYUAN_ANCHOR not in text:
        raise RuntimeError(f"anchor not found in {path}")
    path.write_text(text.replace(HUNYUAN_ANCHOR, HUNYUAN_FAST, 1), encoding="utf-8")
    print("patched", path, "fast coarse checkpoint loading")


def main() -> int:
    loader_path = TARGET.parent / "loader.py"
    conditioner_path = TARGET.parent.parent / "models" / "conditioners" / "image.py"
    text = TARGET.read_text(encoding="utf-8")
    TARGET.write_text(patch_cfg(text), encoding="utf-8")
    print("patched", TARGET, "batched CFG guidance")
    patch_loader(loader_path)
    patch_conditioner(conditioner_path)
    patch_hunyuan(HUNYUAN)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
