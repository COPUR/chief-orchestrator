"""Runs the real torch backend on a tiny random model (CPU, no downloads). Skipped without torch."""

import pytest

torch = pytest.importorskip("torch")
pytest.importorskip("peft")
from tokenizers import Tokenizer, models, pre_tokenizers, trainers, decoders  # noqa: E402
from transformers import PreTrainedTokenizerFast, Qwen2Config, Qwen2ForCausalLM  # noqa: E402
from peft import LoraConfig, get_peft_model  # noqa: E402

import nightly_backend as B  # noqa: E402
import nightly_train as T  # noqa: E402

TEMPLATE = "{% for m in messages %}<s>{{ m['role'] }}: {{ m['content'] }}</s>{% endfor %}{% if add_generation_prompt %}<s>assistant: {% endif %}"


def tiny_tok():
    t = Tokenizer(models.BPE(unk_token="<unk>"))
    t.pre_tokenizer = pre_tokenizers.ByteLevel(add_prefix_space=False)
    t.decoder = decoders.ByteLevel()
    t.train_from_iterator(
        ["VERDICT: APPROVE REQUEST_CHANGES user assistant system synthetic text"],
        trainers.BpeTrainer(vocab_size=400, special_tokens=["<unk>", "<s>", "</s>"], initial_alphabet=pre_tokenizers.ByteLevel.alphabet(), show_progress=False),
    )
    tok = PreTrainedTokenizerFast(tokenizer_object=t, eos_token="</s>", unk_token="<unk>")
    tok.chat_template = TEMPLATE
    return tok


def test_backend_trains_and_restores(tmp_path):
    cfg = dict(T.CFG, max_seq_len=512, max_new_tokens=4, grad_accum=2, sft_lr=1e-2, dpo_lr=1e-2)
    tok = tiny_tok()
    torch.manual_seed(0)
    model = Qwen2ForCausalLM(
        Qwen2Config(vocab_size=len(tok), hidden_size=32, intermediate_size=64, num_hidden_layers=1, num_attention_heads=4, num_key_value_heads=2)
    )
    champ = tmp_path / "champ"
    get_peft_model(model, LoraConfig(r=4, target_modules=["q_proj", "v_proj"], task_type="CAUSAL_LM")).save_pretrained(champ)
    model = Qwen2ForCausalLM(model.config)
    be = B.TorchBackend(cfg, 1, lambda *a: None, model=model, tok=tok)
    assert be.env()["torch"]
    be.load_base()
    assert len(be.generate(["a", "b"], adapter=False)) == 2
    be.load_adapter(str(champ))
    assert len(be.generate(["a"], adapter=False)) == 1
    assert len(be.generate(["a", "b"], sample=True, n=3)) == 6
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    good, bad = [{"role": "assistant", "content": "VERDICT: APPROVE"}], [{"role": "assistant", "content": "VERDICT: REQUEST_CHANGES"}]
    info = be.train_sft([{"messages": msgs + good}] * 4)
    assert info["steps"] == 2 and info["oom_skipped"] == 0
    snap = be.snapshot()
    info = be.train_dpo([{"prompt": msgs, "chosen": good, "rejected": bad}] * 4, 512)
    assert info["steps"] == 2
    assert any(not torch.equal(a, b) for a, b in zip(snap, be.snapshot()))
    be.restore(snap)
    assert all(torch.equal(a, b) for a, b in zip(snap, be.snapshot()))
    be.save(str(tmp_path / "out"))
    assert (tmp_path / "out" / "adapter_model.safetensors").exists()
