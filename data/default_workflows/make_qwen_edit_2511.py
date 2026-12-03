"""Writes the Qwen-Image-Edit-2511 workflows (single and double image) in ComfyUI API format.

    python data/default_workflows/make_qwen_edit_2511.py

Qwen-Image-Edit-2511 (Apache-2.0) with the Lightning 8-step LoRA, int8 convrot weights, Qwen2.5-VL-7B text encoder,
as ComfyUI's own template wires it: the inputs scaled to about 1 megapixel, image 1 also the starting latent, the
reference latents with index_timestep_zero, CFGNorm; the result scaled back to image 1's size (the edit workflows'
contract: output size follows image 1).
"""
import json, pathlib

HERE = pathlib.Path(__file__).parent
UNET = "qwen_image_edit_2511_int8_convrot.safetensors"
LORA = "Qwen-Image-Edit-2511-Lightning-8steps-V1.0-bf16.safetensors"
CLIP = "qwen_2.5_vl_7b_fp8_scaled.safetensors"
VAE = "qwen_image_vae.safetensors"
STEPS = 8


def node(cls, title, **inputs):
    return {"inputs": inputs, "class_type": cls, "_meta": {"title": title}}


def build(images: int) -> dict:
    wf = {}
    loads = []
    for i in range(1, images + 1):
        title = "Load Image" if images == 1 else f"Load Image {i}"
        wf[f"{i}"] = node("LoadImage", title, image="example.png")
        wf[f"{10 + i}"] = node("ImageScaleToTotalPixels", f"Scale Image {i}", image=[f"{i}", 0],
                               upscale_method="lanczos", megapixels=1.0, resolution_steps=16)
        loads.append(f"{10 + i}")
    wf["20"] = node("UNETLoader", "UNET Loader", unet_name=UNET, weight_dtype="default")
    wf["21"] = node("LoraLoaderModelOnly", "Lightning LoRA", model=["20", 0], lora_name=LORA, strength_model=1.0)
    wf["22"] = node("ModelSamplingAuraFlow", "Model Sampling", model=["21", 0], shift=3.1, sampling="flow")
    wf["23"] = node("CFGNorm", "CFG Norm", model=["22", 0], strength=1.0, pre_cfg=False)
    wf["24"] = node("CLIPLoader", "CLIP Loader", clip_name=CLIP, type="qwen_image", device="default")
    wf["25"] = node("VAELoader", "VAE Loader", vae_name=VAE)
    refs = {f"image{k + 1}": [src, 0] for k, src in enumerate(loads)}
    wf["30"] = node("TextEncodeQwenImageEditPlus", "Text Encode (Positive)", clip=["24", 0], vae=["25", 0],
                    prompt="make it night", **refs)
    wf["31"] = node("TextEncodeQwenImageEditPlus", "Text Encode (Negative)", clip=["24", 0], vae=["25", 0],
                    prompt="", **refs)
    wf["32"] = node("FluxKontextMultiReferenceLatentMethod", "Reference Method (Positive)", conditioning=["30", 0],
                    reference_latents_method="index_timestep_zero")
    wf["33"] = node("FluxKontextMultiReferenceLatentMethod", "Reference Method (Negative)", conditioning=["31", 0],
                    reference_latents_method="index_timestep_zero")
    wf["34"] = node("VAEEncode", "VAE Encode", pixels=[loads[0], 0], vae=["25", 0])
    wf["40"] = node("KSampler", "KSampler", model=["23", 0], positive=["32", 0], negative=["33", 0],
                    latent_image=["34", 0], seed=1000, steps=STEPS, cfg=1.0, sampler_name="euler",
                    scheduler="simple", denoise=1.0)
    wf["41"] = node("VAEDecode", "VAE Decode", samples=["40", 0], vae=["25", 0])
    wf["42"] = node("GetImageSize", "Source Size", image=["1", 0])
    wf["43"] = node("ImageScale", "Back To Source Size", image=["41", 0], upscale_method="lanczos",
                    width=["42", 0], height=["42", 1], crop="disabled")
    wf["50"] = node("SaveImage", "Save Image", images=["43", 0], filename_prefix="qwen_edit_2511")
    return wf


for count, name in ((1, "image_qwen_image_edit_2511_single_image"), (2, "image_qwen_image_edit_2511_double_image")):
    (HERE / "workflow" / f"{name}.json").write_text(json.dumps(build(count), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("wrote", name)
