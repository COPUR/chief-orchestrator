# Feature-Adoption Record: Nightly ML CI CPU Dependencies (PLT-165)

Pinned in `.github/workflows/ci.yml` (`docs-and-hygiene` job) solely to execute `tests/unit/nightly_ml/test_backend_tiny.py` on CPU in CI without excluding `deploy/vm/nightly-ml/nightly_backend.py` from coverage.

## 1. `torch==2.6.0+cpu` (from CPU wheel index `https://download.pytorch.org/whl/cpu`)
- **Release diff / notable changes:** PyTorch 2.6 changes `torch.load(..., weights_only=True)` as the default (breaking if loading untrusted pickle checkpoints), drops Python 3.8, and improves `torch.compile` CPU inductor stability.
- **Adoption decision:** **Justified no-adopt** of `torch.compile` in CI (tiny random-weight unit test runs in <2s in eager mode; `nightly_backend.py` uses `safetensors` via `peft`/`transformers`, so `weights_only=True` default is compatible and safer).

## 2. `transformers==5.27.1`
- **Release diff / notable changes:** Updated `Trainer` / `TrainingArguments` defaults, stricter tokenizer/chat-template handling, deprecation of legacy `evaluation_strategy` in favor of `eval_strategy`.
- **Adoption decision:** **Adopted** at pinned version `5.27.1` to match the byte-identical DS `nightly_backend.py` contract; no new features introduced beyond what `nightly_backend.py` calls.

## 3. `peft==0.22.0`
- **Release diff / notable changes:** LoRA `LoraConfig` and `safetensors` adapter serialization updates, improved adapter merge/unload validation.
- **Adoption decision:** **Adopted** at pinned version `0.22.0` to match the byte-identical DS `nightly_backend.py` LoRA SFT/DPO contract; adapter weights remain verified by SHA-256 (`adapter_model.safetensors` and `adapter_sft.tgz`).
