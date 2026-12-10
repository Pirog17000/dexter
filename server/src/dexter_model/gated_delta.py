"""The chunked gated delta rule of Qwen 3.5's linear attention, in plain PyTorch.

flash-linear-attention runs it in Triton, which this project installs on Linux only.
Everywhere else transformers falls back to torch_chunk_gated_delta_rule, which walks
each chunk row by row in Python: about 11 000 small GPU calls for one step of the
0.8B model, 0.41 s on an RTX 3090. The function here gives the same result in
0.08 s, from two changes that leave the math alone:

  * the row loop builds the inverse of a unit lower-triangular matrix, so one
    batched triangular solve replaces it;
  * the chunk length is a free choice of the algorithm, so longer chunks mean fewer
    trips through Python.
"""

import torch
import torch.nn.functional as F
from torch import Tensor, nn
from transformers.models.qwen3_5 import modeling_qwen3_5 as qwen

# The fastest of 64 to 4096 for a 1366x768 frame on an RTX 3090. Longer chunks make
# the triangular solve, which is cubic in the chunk, cost more than the loop saves.
CHUNK = 128


def l2norm(x: Tensor, eps: float = 1e-6) -> Tensor:
    return x * torch.rsqrt((x * x).sum(dim=-1, keepdim=True) + eps)


def chunk_gated_delta_rule(
    query: Tensor,
    key: Tensor,
    value: Tensor,
    g: Tensor,
    beta: Tensor,
    chunk_size: int | None = None,
    initial_state: Tensor | None = None,
    output_final_state: bool = False,
    use_qk_l2norm_in_kernel: bool = False,
    *,
    chunk: int = CHUNK,
) -> tuple[Tensor, Tensor | None]:
    """Takes and returns what transformers' torch_chunk_gated_delta_rule does.

    `chunk_size` is what the layer asks for, always 64, and is ignored: `chunk` is
    the length used. It works in float32 with autocast off, as the fallback does.
    """
    initial_dtype = query.dtype
    with torch.autocast(query.device.type, enabled=False):
        query, key, value, beta, g = (
            x.transpose(1, 2).contiguous().float()
            for x in (query, key, value, beta, g)
        )
        if use_qk_l2norm_in_kernel:
            query, key = l2norm(query), l2norm(key)
        batch, heads, length, key_dim = key.shape
        value_dim = value.shape[-1]
        size = min(chunk, length)
        pad = (-length) % size
        if pad:
            query, key, value = (F.pad(x, (0, 0, 0, pad)) for x in (query, key, value))
            beta, g = F.pad(beta, (0, pad)), F.pad(g, (0, pad))
        chunks = (length + pad) // size
        query = query * key_dim**-0.5

        def chunked(x: Tensor) -> Tensor:
            return x.reshape(batch, heads, chunks, size, x.shape[-1])

        value_beta = chunked(value * beta.unsqueeze(-1))
        key_beta = chunked(key * beta.unsqueeze(-1))
        query, key = chunked(query), chunked(key)
        g = g.reshape(batch, heads, chunks, size).cumsum(dim=-1)
        decay = (g.unsqueeze(-1) - g.unsqueeze(-2)).tril().exp().tril()

        # (I + L)^-1, where L is the strictly lower part of the decayed key overlaps.
        system = ((key_beta @ key.transpose(-1, -2)) * decay).tril(-1)
        system.diagonal(dim1=-2, dim2=-1).fill_(1.0)
        identity = torch.eye(size, dtype=system.dtype, device=system.device)
        mixing = torch.linalg.solve_triangular(
            system, identity.expand_as(system), upper=False, unitriangular=True
        )

        value_mixed = (mixing @ value_beta).unbind(2)
        key_decayed = mixing @ (key_beta * g.exp().unsqueeze(-1))
        local = ((query @ key.transpose(-1, -2)) * decay).tril().unbind(2)
        readers = torch.cat([key_decayed, query * g.exp().unsqueeze(-1)], dim=-2)
        readers = readers.unbind(2)
        last = g[..., -1]
        carry = key * (last.unsqueeze(-1) - g).exp().unsqueeze(-1)
        carry = carry.transpose(-1, -2).unbind(2)
        fade = last.exp()[..., None, None].unbind(2)

        state = (
            value.new_zeros(batch, heads, key_dim, value_dim)
            if initial_state is None
            else initial_state.to(value)
        )
        outputs = []
        for index in range(chunks):
            read = readers[index] @ state
            fresh = value_mixed[index] - read[:, :, :size]
            outputs.append(read[:, :, size:] + local[index] @ fresh)
            state = state * fade[index] + carry[index] @ fresh
        output = torch.stack(outputs, dim=2)
        output = output.reshape(batch, heads, chunks * size, value_dim)[:, :, :length]
    output = output.transpose(1, 2).contiguous().to(initial_dtype)
    return output, (state if output_final_state else None)


def bind_chunk_gated_delta_rule(model: nn.Module) -> int:
    """Gives each linear-attention layer that would run transformers' fallback the
    function above, and leaves a layer that has the Triton kernel as it is.
    Returns how many layers changed."""
    bound = 0
    for module in model.modules():
        current = getattr(module, "chunk_gated_delta_rule", None)
        if current is qwen.torch_chunk_gated_delta_rule:
            module.chunk_gated_delta_rule = chunk_gated_delta_rule
            bound += 1
    return bound
