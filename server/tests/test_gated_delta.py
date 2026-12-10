import pytest
import torch
from transformers.models.qwen3_5.modeling_qwen3_5 import torch_chunk_gated_delta_rule

from dexter_model.gated_delta import bind_chunk_gated_delta_rule, chunk_gated_delta_rule

HEADS, KEY_DIM, VALUE_DIM = 2, 8, 12


def inputs(length: int, seed: int = 0, batch: int = 2) -> dict[str, torch.Tensor]:
    draw = torch.Generator().manual_seed(seed)
    shape = (batch, length, HEADS)
    return {
        "query": torch.randn(*shape, KEY_DIM, generator=draw),
        "key": torch.randn(*shape, KEY_DIM, generator=draw),
        "value": torch.randn(*shape, VALUE_DIM, generator=draw),
        "g": -torch.rand(*shape, generator=draw),
        "beta": torch.rand(*shape, generator=draw),
    }


@pytest.mark.parametrize("length", [1, 2, 63, 64, 65, 200])
@pytest.mark.parametrize("chunk", [4, 64, 128])
def test_it_gives_what_the_transformers_fallback_gives(length, chunk):
    given = inputs(length)
    initial = torch.randn(2, HEADS, KEY_DIM, VALUE_DIM, generator=torch.Generator().manual_seed(1))
    for state in (None, initial):
        want, want_state = torch_chunk_gated_delta_rule(
            **given, initial_state=state, output_final_state=True, use_qk_l2norm_in_kernel=True
        )
        got, got_state = chunk_gated_delta_rule(
            **given, initial_state=state, output_final_state=True, use_qk_l2norm_in_kernel=True, chunk=chunk
        )
        assert got.dtype == want.dtype
        torch.testing.assert_close(got, want, rtol=1e-4, atol=1e-5)
        torch.testing.assert_close(got_state, want_state, rtol=1e-4, atol=1e-5)


def test_the_final_state_is_returned_only_when_asked_for():
    _, state = chunk_gated_delta_rule(**inputs(10))
    assert state is None


def test_half_precision_goes_in_and_comes_out():
    given = {name: tensor.to(torch.bfloat16) for name, tensor in inputs(70).items()}
    want, _ = torch_chunk_gated_delta_rule(**given, use_qk_l2norm_in_kernel=True)
    got, _ = chunk_gated_delta_rule(**given, use_qk_l2norm_in_kernel=True)
    assert got.dtype == torch.bfloat16
    torch.testing.assert_close(got.float(), want.float(), rtol=0.05, atol=0.02)


class Layer(torch.nn.Module):
    def __init__(self, kernel):
        super().__init__()
        self.chunk_gated_delta_rule = kernel


def test_only_a_layer_on_the_fallback_is_rebound():
    def triton_kernel():
        raise AssertionError("not called")

    fallback, fast = Layer(torch_chunk_gated_delta_rule), Layer(triton_kernel)
    model = torch.nn.Sequential(fallback, fast, torch.nn.Linear(2, 2))
    assert bind_chunk_gated_delta_rule(model) == 1
    assert fallback.chunk_gated_delta_rule is chunk_gated_delta_rule
    assert fast.chunk_gated_delta_rule is triton_kernel


def test_no_layer_of_a_loaded_model_runs_the_fallback(tiny_runner):
    layers = [
        module for module in tiny_runner.backend.policy.modules() if hasattr(module, "chunk_gated_delta_rule")
    ]
    assert layers
    assert all(layer.chunk_gated_delta_rule is not torch_chunk_gated_delta_rule for layer in layers)
