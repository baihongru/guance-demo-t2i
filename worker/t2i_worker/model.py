"""Pinned CPU model loading and generation."""
import ctypes
import gc
import hashlib
import json
from pathlib import Path

WIDTH, HEIGHT, GUIDANCE_SCALE = 256, 256, 7.5

MODEL_ID = "segmind/tiny-sd"
MODEL_REVISION = "cad0bd7495fa6c4bcca01b19a723dc91627fe84f"

MODEL_FILES = frozenset([
    "model_index.json", "scheduler/scheduler_config.json", "text_encoder/config.json",
    "text_encoder/pytorch_model.bin", "tokenizer/merges.txt", "tokenizer/special_tokens_map.json",
    "tokenizer/tokenizer_config.json", "tokenizer/vocab.json", "unet/config.json",
    "unet/diffusion_pytorch_model.bin", "vae/config.json", "vae/diffusion_pytorch_model.bin",
])


def release_memory():
    gc.collect()
    library = ctypes.CDLL(None)
    if hasattr(library, "malloc_trim"):
        library.malloc_trim(0)


def verify_model(path):
    manifest = json.loads((path / "manifest.json").read_text())
    if manifest.get("model") != MODEL_ID or manifest.get("revision") != MODEL_REVISION or not manifest.get("files"):
        raise ValueError("model manifest does not match the supported revision")
    names = [item["path"] for item in manifest["files"]]
    if len(names) != len(MODEL_FILES) or set(names) != MODEL_FILES:
        raise ValueError("model manifest must contain every required file exactly once")
    expected = json.loads(Path(__file__).with_name("model-manifest.json").read_text())
    if {item["path"]: item for item in manifest["files"]} != {item["path"]: item for item in expected["files"]}:
        raise ValueError("model manifest checksums do not match the pinned model")
    for item in manifest["files"]:
        file = (path / item["path"]).resolve()
        if not file.is_relative_to(path.resolve()):
            raise ValueError("invalid model manifest path")
        with file.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        if file.stat().st_size != item["bytes"] or digest != item["sha256"]:
            raise ValueError("model checksum mismatch: " + item["path"])
    return manifest


class DiffusionModel:
    def __init__(self, settings):
        import torch
        from diffusers import StableDiffusionPipeline
        self.manifest = verify_model(settings.model_path)
        torch.set_num_threads(settings.threads)
        torch.set_num_interop_threads(1)
        self.pipe = StableDiffusionPipeline.from_pretrained(str(settings.model_path), torch_dtype=torch.float32,
                     local_files_only=True, low_cpu_mem_usage=True, use_safetensors=False).to("cpu")
        self.pipe.set_progress_bar_config(disable=True)
        components = self.pipe.components
        self.modules = tuple(name for name, module in components.items() if isinstance(module, torch.nn.Module))
        for module in (self.pipe.text_encoder, self.pipe.unet, self.pipe.vae):
            module.eval()
        self.pipe.enable_attention_slicing("auto")
        self.pipe.enable_vae_tiling()
        self.pipe.vae.tile_sample_min_size = 128
        self.pipe.vae.tile_latent_min_size = 128 // (2 ** (len(self.pipe.vae.config.block_out_channels) - 1))
        release_memory()

    def generate(self, prompt, steps, seed, progress):
        import torch
        with torch.inference_mode():
            return self.pipe(prompt=prompt, height=HEIGHT, width=WIDTH, num_inference_steps=steps,
                             guidance_scale=GUIDANCE_SCALE, generator=torch.Generator("cpu").manual_seed(seed),
                             callback_on_step_end=progress).images[0]
