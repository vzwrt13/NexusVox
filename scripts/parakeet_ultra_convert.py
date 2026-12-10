"""Put the Parakeet Ultra weights onto NVIDIA's Parakeet TDT 0.6B v3 `.nemo`, for the NeMo container.

`moondream/parakeet-ultra` ships `model.safetensors` in the Hugging Face Transformers layout
(`ParakeetForTDT`): the same network as v3 (same tokenizer, same shapes), different tensor names. This renames
each tensor to its NeMo name, casts it to fp32 and loads it into a model restored from NVIDIA's own v3 `.nemo`;
everything the weights file does not hold (the feature extractor's filterbank and window, the tokenizer, the
config) stays as NVIDIA shipped it. The checkpoint's VAD head (`vad_head.*`) has no place in v3 and is dropped.

Nothing is guessed: the conversion stops if a v3 parameter or buffer has no source tensor, if a source tensor has
another shape than its target, or if the weights file holds a tensor that is neither mapped nor the VAD head. Only
the safetensors format is read (no pickle) and only NVIDIA's own `.nemo` is restored.

Run it inside the container image the app uses (NeMo installed), with the model folder mounted:

    docker run --rm -v E:/nexusvox-ultra-test:/data -v <repo>/scripts:/scripts nexusvox-parakeet:latest \\
        python /scripts/parakeet_ultra_convert.py --nemo /data/models/v3.nemo \\
        --weights /data/models/moondream-ultra.safetensors --out /data/models/ultra.nemo
"""

from __future__ import annotations

import argparse
import re
import sys

# Transformers name -> NeMo name. `{n}` is a layer index, `{c}` a pre-encode convolution index.
RENAMES = [
    (r"encoder\.subsampling\.layers\.(\d+)\.(weight|bias)", r"encoder.pre_encode.conv.\1.\2"),
    (r"encoder\.subsampling\.linear\.(weight|bias)", r"encoder.pre_encode.out.\1"),
    (r"encoder\.layers\.(\d+)\.norm_feed_forward([12])\.(weight|bias)", r"encoder.layers.\1.norm_feed_forward\2.\3"),
    (
        r"encoder\.layers\.(\d+)\.feed_forward([12])\.(linear[12])\.weight",
        r"encoder.layers.\1.feed_forward\2.\3.weight",
    ),
    (r"encoder\.layers\.(\d+)\.norm_self_att\.(weight|bias)", r"encoder.layers.\1.norm_self_att.\2"),
    (r"encoder\.layers\.(\d+)\.self_attn\.q_proj\.weight", r"encoder.layers.\1.self_attn.linear_q.weight"),
    (r"encoder\.layers\.(\d+)\.self_attn\.k_proj\.weight", r"encoder.layers.\1.self_attn.linear_k.weight"),
    (r"encoder\.layers\.(\d+)\.self_attn\.v_proj\.weight", r"encoder.layers.\1.self_attn.linear_v.weight"),
    (r"encoder\.layers\.(\d+)\.self_attn\.o_proj\.weight", r"encoder.layers.\1.self_attn.linear_out.weight"),
    (r"encoder\.layers\.(\d+)\.self_attn\.relative_k_proj\.weight", r"encoder.layers.\1.self_attn.linear_pos.weight"),
    (r"encoder\.layers\.(\d+)\.self_attn\.bias_u", r"encoder.layers.\1.self_attn.pos_bias_u"),
    (r"encoder\.layers\.(\d+)\.self_attn\.bias_v", r"encoder.layers.\1.self_attn.pos_bias_v"),
    (r"encoder\.layers\.(\d+)\.norm_conv\.(weight|bias)", r"encoder.layers.\1.norm_conv.\2"),
    (r"encoder\.layers\.(\d+)\.conv\.pointwise_conv([12])\.weight", r"encoder.layers.\1.conv.pointwise_conv\2.weight"),
    (r"encoder\.layers\.(\d+)\.conv\.depthwise_conv\.weight", r"encoder.layers.\1.conv.depthwise_conv.weight"),
    (
        r"encoder\.layers\.(\d+)\.conv\.norm\.(weight|bias|running_mean|running_var|num_batches_tracked)",
        r"encoder.layers.\1.conv.batch_norm.\2",
    ),
    (r"encoder\.layers\.(\d+)\.norm_out\.(weight|bias)", r"encoder.layers.\1.norm_out.\2"),
    (r"decoder\.embedding\.weight", "decoder.prediction.embed.weight"),
    (r"decoder\.lstm\.(.+)", r"decoder.prediction.dec_rnn.lstm.\1"),
    (r"encoder_projector\.(weight|bias)", r"joint.enc.\1"),
    (r"decoder\.decoder_projector\.(weight|bias)", r"joint.pred.\1"),
    (r"joint\.head\.(weight|bias)", r"joint.joint_net.2.\1"),
]
DROPPED = re.compile(r"vad_head\..*")


def nemo_name(name: str) -> str | None:
    """The NeMo name of a Transformers tensor; None for the VAD head; ValueError for anything unknown."""
    if DROPPED.fullmatch(name):
        return None
    for pattern, target in RENAMES:
        if re.fullmatch(pattern, name):
            return re.sub(pattern, target, name)
    raise ValueError(f"no rename rule for tensor {name!r}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--nemo", required=True, help="NVIDIA's parakeet-tdt-0.6b-v3.nemo")
    ap.add_argument("--weights", required=True, help="moondream/parakeet-ultra model.safetensors")
    ap.add_argument("--out", required=True, help="the converted .nemo to write")
    ap.add_argument("--check-only", action="store_true", help="map and check every tensor, write nothing")
    args = ap.parse_args()

    import torch
    from nemo.collections.asr.models import ASRModel
    from safetensors.torch import load_file

    model = ASRModel.restore_from(args.nemo, map_location="cpu")
    target = model.state_dict()
    source = load_file(args.weights, device="cpu")

    converted: dict[str, torch.Tensor] = {}
    dropped = []
    for name, tensor in source.items():
        new = nemo_name(name)
        if new is None:
            dropped.append(name)
            continue
        if new in converted:
            sys.exit(f"two tensors map to {new}")
        if new not in target:
            sys.exit(f"{name} -> {new}: not a parameter of the v3 model")
        if tuple(tensor.shape) != tuple(target[new].shape):
            sys.exit(f"{name} -> {new}: shape {tuple(tensor.shape)}, v3 has {tuple(target[new].shape)}")
        # Integer buffers (num_batches_tracked) keep their type; the weights go to fp32.
        converted[new] = tensor.to(target[new].dtype) if not tensor.is_floating_point() else tensor.float()

    # What the weights file does not provide must be a buffer NVIDIA ships fixed (feature extractor).
    missing = sorted(set(target) - set(converted))
    fixed = [k for k in missing if k.startswith("preprocessor.")]
    lacking = [k for k in missing if k not in fixed]
    print(f"tensors in the weights file: {len(source)}; mapped: {len(converted)}; dropped (VAD head): {len(dropped)}")
    print(f"v3 tensors kept from NVIDIA's file (feature extractor): {fixed}")
    if lacking:
        sys.exit(f"{len(lacking)} v3 tensors have no source, refusing: {lacking[:10]}")
    changed = sum(
        1 for k, v in converted.items() if v.is_floating_point() and not torch.equal(v, target[k].to(v.dtype))
    )
    print(f"tensors that differ from v3: {changed} of {len(converted)}")

    model.load_state_dict({**target, **converted}, strict=True)
    if args.check_only:
        print("check only: nothing written")
        return
    model.save_to(args.out)
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
