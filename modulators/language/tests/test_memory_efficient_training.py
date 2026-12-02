"""Trainer memory for large models: no spare model copy, 8-bit AdamW with fallback,
bf16 + gradient checkpointing on the Qwen3.5 architecture (tiny config, CPU).

Run: pytest modulators/language/tests/test_memory_efficient_training.py
(needs torch, transformers with Qwen3.5 support, and the ephapsys SDK).
"""
import copy
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

torch = pytest.importorskip("torch")
transformers = pytest.importorskip("transformers")

_PATH = Path(__file__).resolve().parents[1] / "train_language.py"


@pytest.fixture()
def tl():
    spec = importlib.util.spec_from_file_location("train_language_mem_under_test", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- optimizer choice

@pytest.mark.parametrize("choice,mem,bnb,expected", [
    ("auto", True, True, "adamw8bit"),
    ("auto", True, False, "adamw"),      # clean fallback
    ("auto", False, True, "adamw"),      # 8-bit only with MEMORY_EFFICIENT
    ("adamw", True, True, "adamw"),
    ("adamw8bit", False, True, "adamw8bit"),
    ("AdamW8bit", True, True, "adamw8bit"),
])
def test_resolve_optimizer(tl, choice, mem, bnb, expected):
    kind, _reason = tl.resolve_optimizer(choice, mem, bnb_available=bnb)
    assert kind == expected


def test_explicit_8bit_without_bitsandbytes_is_an_error(tl):
    with pytest.raises(RuntimeError, match="bitsandbytes"):
        tl.resolve_optimizer("adamw8bit", True, bnb_available=False)
    with pytest.raises(ValueError):
        tl.resolve_optimizer("sgd", True, bnb_available=True)


def test_make_optimizer_uses_bitsandbytes_for_8bit(tl, monkeypatch):
    made = {}

    class AdamW8bit(torch.optim.AdamW):
        def __init__(self, params, lr):
            made["lr"] = lr
            super().__init__(params, lr=lr)

    fake = types.ModuleType("bitsandbytes")
    fake.optim = types.SimpleNamespace(AdamW8bit=AdamW8bit)
    monkeypatch.setitem(sys.modules, "bitsandbytes", fake)
    p = [torch.nn.Parameter(torch.zeros(2))]
    assert isinstance(tl.make_optimizer(p, 1e-4, "adamw8bit"), AdamW8bit) and made["lr"] == 1e-4
    assert type(tl.make_optimizer(p, 1e-4, "adamw")) is torch.optim.AdamW


def test_release_training_state_drops_grads_and_optimizer_state(tl):
    lin = torch.nn.Linear(4, 4)
    opt = torch.optim.AdamW(lin.parameters(), lr=1e-3)
    lin(torch.ones(1, 4)).sum().backward()
    opt.step()
    assert opt.state and lin.weight.grad is not None
    tl.release_training_state(lin, opt)
    assert not opt.state
    assert all(p.grad is None for p in lin.parameters())


# --------------------------------------------------------------------------- tiny Qwen3.5

def _tiny_qwen35():
    try:
        from transformers import Qwen3_5ForCausalLM, Qwen3_5TextConfig
    except ImportError:
        pytest.skip("transformers without Qwen3.5")
    cfg = Qwen3_5TextConfig(
        vocab_size=64, hidden_size=32, intermediate_size=64, num_hidden_layers=2,
        layer_types=["linear_attention", "full_attention"],
        num_attention_heads=2, num_key_value_heads=1, head_dim=16,
        linear_num_key_heads=2, linear_num_value_heads=2, linear_key_head_dim=8, linear_value_head_dim=8,
        max_position_embeddings=128,
    )
    torch.manual_seed(0)
    return Qwen3_5ForCausalLM(cfg).to(torch.bfloat16)


def _train_steps(tl, model, freeze_base=False, steps=3, indisp_from=1):
    from ephapsys.ecm import inject_ecm
    from ephapsys.modulation import compute_indispensability_loss

    inject_ecm(model, epsilon=0.39, lambda_init_mag=0.155, phi="identity", ecm_init="identity",
               variant="multiplicative", hidden_dim=model.config.hidden_size)
    tl.enable_gradient_checkpointing(model)
    assert model.is_gradient_checkpointing and model.config.use_cache is False
    if freeze_base:
        for n, p in model.named_parameters():
            p.requires_grad = "lambda_ecm" in n
        params = [p for p in model.parameters() if p.requires_grad]
    else:
        params = list(model.parameters())
    opt = tl.make_optimizer(params, 1e-4, "adamw")
    model.train()
    ids = torch.randint(0, 64, (1, 12))
    inputs = {"input_ids": ids, "attention_mask": torch.ones_like(ids)}
    lam = dict(model.named_parameters())["lambda_ecm"]
    lam_before = lam.detach().clone()
    for step in range(steps):
        out = model(**inputs, labels=ids)
        loss = out.loss
        if step >= indisp_from:
            loss = compute_indispensability_loss(model, {**inputs, "labels": ids.clone()},
                                                 alpha=2.9, beta=0.012)["total_loss"]
        opt.zero_grad()
        loss.backward()
        assert lam.grad is not None and torch.isfinite(lam.grad.float()).all()
        opt.step()
        assert torch.isfinite(loss.float())
    assert not torch.equal(lam.detach(), lam_before)
    tl.release_training_state(model, opt)
    tl.disable_gradient_checkpointing(model)
    assert not model.is_gradient_checkpointing and model.config.use_cache is True


def test_bf16_grad_checkpointing_trains_qwen35_jointly(tl):
    model = _tiny_qwen35()
    w = model.model.layers[0].mlp.down_proj.weight
    w_before = w.detach().clone()
    _train_steps(tl, model)
    assert not torch.equal(w.detach(), w_before)  # W trained too (joint W + Λ)
    assert model.dtype == torch.bfloat16


def test_bf16_grad_checkpointing_trains_lambda_only_with_frozen_base(tl):
    # Non-reentrant checkpointing still gives Λ gradients when no input requires grad.
    _train_steps(tl, _tiny_qwen35(), freeze_base=True)


# --------------------------------------------------------------------------- the trainer itself

class _FakeClient:
    """Stands in for ModulatorClient; records which model objects each phase saw."""

    instances = []

    def __init__(self, base_url, api_key, recipe, model_dir):
        self.base_url, self.api_key = base_url, api_key
        self.recipe, self.model_dir = recipe, model_dir
        self.eval_models, self.finalized = [], None
        _FakeClient.instances.append(self)

    def wait_for_job_id(self, template_id):
        return {"DesiredModulation": self.recipe, "Modulation": {}}, "job-1"

    def download_and_extract_model(self, template_id, run_dir):
        return str(self.model_dir)

    def compute_language_metrics_stream(self, model, tokenizer, model_id, **kw):
        self.eval_models.append(model)
        yield {"step": 1, "total": 1, "accuracy": 0.1, "loss": 2.0, "perplexity": 7.4}

    def upload_baseline_metrics(self, *a, **k):
        pass

    def inject_ecm_from_trial(self, job_id, encoder, last_cfg=None, last_score=None):
        from ephapsys.ecm import inject_ecm
        inject_ecm(encoder, epsilon=0.39, lambda_init_mag=0.155, phi="identity", ecm_init="identity",
                   variant="multiplicative", hidden_dim=encoder.config.hidden_size)
        return dict(last_cfg)

    def _report_model_metrics(self, *a, **k):
        pass

    def finalize_and_certify(self, run_dir, model, processor, metrics, variant, job_id, template_id, **kw):
        self.finalized = {"model": model, "metrics": metrics, "kw": kw}

    def stop_heartbeat(self, *a):
        pass

    def set_heartbeat_progress(self, **kw):
        pass


def _tokenizer_dir(path):
    from tokenizers import Tokenizer, models, pre_tokenizers
    from transformers import PreTrainedTokenizerFast

    vocab = {w: i for i, w in enumerate(["<pad>", "<eos>", "<unk>"] + [f"w{i}" for i in range(40)]
                                        + ["What", "is", "your", "name?", "Hello", "world."])}
    tok = Tokenizer(models.WordLevel(vocab=vocab, unk_token="<unk>"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    fast = PreTrainedTokenizerFast(tokenizer_object=tok, eos_token="<eos>", pad_token="<pad>", unk_token="<unk>")
    fast.save_pretrained(path)


def test_manual_run_keeps_one_model_and_trains_in_bf16(tl, tmp_path, monkeypatch):
    model_dir = tmp_path / "snapshot"
    _tiny_qwen35().save_pretrained(model_dir)
    _tokenizer_dir(model_dir)
    rows = [{"text": " ".join(f"w{(i + j) % 40}" for j in range(10))} for i in range(4)]
    recipe = {
        "mode": "manual", "variant": "multiplicative", "epsilon": 0.39, "lambda0": 0.155,
        "phi": "identity", "ecm_init": "identity", "governance_mode": "indispensable",
        "kpi": {"maxSteps": 3}, "dataset": {"kind": "file", "path": "train.jsonl"},
        "indispensability": {"enabled": True, "alpha": 2.9, "beta": 0.012, "min_steps": 1},
    }
    _FakeClient.instances = []
    monkeypatch.setattr(tl, "ModulatorClient",
                        lambda base_url, api_key: _FakeClient(base_url, api_key, recipe, model_dir))
    fake_ds = types.ModuleType("datasets")
    fake_ds.load_dataset = lambda *a, **k: rows
    monkeypatch.setitem(sys.modules, "datasets", fake_ds)

    copies = []
    real_deepcopy = copy.deepcopy

    def spy_deepcopy(obj, *a, **k):
        if isinstance(obj, torch.nn.Module):
            copies.append(type(obj).__name__)
        return real_deepcopy(obj, *a, **k)

    monkeypatch.setattr(copy, "deepcopy", spy_deepcopy)
    for name in ("AOC_DATASET_PATH", "OPTIMIZER", "FREEZE_BASE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("INDISP_MIN_STEPS", "1")
    monkeypatch.setattr(sys, "argv", [
        "train_language.py", "--base_url", "http://127.0.0.1:9", "--api_key", "tok",
        "--model_template_id", "model_temp_x", "--outdir", str(tmp_path / "out"),
        "--auto_start", "0", "--memory-efficient",
    ])

    tl._main()

    mc = _FakeClient.instances[-1]
    assert copies == []  # no spare full-model copy (was: baseline deepcopy)
    trained = mc.finalized["model"]
    assert mc.eval_models[0] is trained  # baseline eval ran on the same object, before ECM injection
    assert trained.dtype == torch.bfloat16
    assert "lambda_ecm" in dict(trained.named_parameters())
    assert all(p.grad is None for p in trained.parameters())  # grads released before finalize
    assert mc.finalized["kw"]["indispensability_metrics"] is not None
    summary = json.loads(next((tmp_path / "out").glob("run_*/summary.json")).read_text())
    assert summary["mode"] == "manual"
