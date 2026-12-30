"""nightly_backend.py - torch/PEFT side of nightly_train.py (VRAM rules of run4/run5)."""

import os
import random
import time
import torch
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer

SYS = (
    "You are an SDLC decision assistant for a seven-chief agent delivery pipeline. Answer with the decision or review verdict, "
    "the evidence, and the next step. You only advise; gates and the owner decide."
)


class TorchBackend:
    OOM = torch.cuda.OutOfMemoryError

    def __init__(self, cfg, seed, log, model=None, tok=None):
        self.cfg, self.seed, self.log, self.model, self.tok = cfg, seed, log, model, tok
        random.seed(seed)
        torch.manual_seed(seed)

    def env(self):
        import peft
        import transformers

        return {
            "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
            "torch": torch.__version__,
            "transformers": transformers.__version__,
            "peft": peft.__version__,
            "alloc_conf": os.environ.get("PYTORCH_CUDA_ALLOC_CONF"),
        }

    def load_base(self):
        if self.model is None:
            self.tok = AutoTokenizer.from_pretrained(self.cfg["base_model"])
            self.model = AutoModelForCausalLM.from_pretrained(self.cfg["base_model"], dtype=torch.bfloat16, device_map="auto")
        if self.tok.pad_token is None:
            self.tok.pad_token = self.tok.eos_token

    def load_adapter(self, d):
        self.model = PeftModel.from_pretrained(self.model, d, is_trainable=True)
        if not any(p.requires_grad for p in self.model.parameters()):
            raise RuntimeError("adapter loaded but has no LoRA parameters")

    def save(self, d):
        self.model.save_pretrained(d)
        self.tok.save_pretrained(d)

    def _chat(self, msgs, gen):
        try:
            return self.tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=gen, enable_thinking=False)
        except TypeError:
            return self.tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=gen)

    @torch.no_grad()
    def generate(self, prompts, sample=False, n=1, adapter=True):
        m = self.model
        if not adapter and isinstance(m, PeftModel):
            with m.disable_adapter():
                return self._gen(prompts, sample, n)
        return self._gen(prompts, sample, n)

    def _gen(self, prompts, sample, n):
        self.model.eval()
        self.tok.padding_side = "left"
        bs, outs = (2 if sample else 8), []
        for i in range(0, len(prompts), bs):
            ch = [self._chat([{"role": "system", "content": SYS}, {"role": "user", "content": p}], True) for p in prompts[i : i + bs]]
            enc = self.tok(ch, return_tensors="pt", padding=True, truncation=True, max_length=self.cfg["max_seq_len"]).to(self.model.device)
            kw = dict(max_new_tokens=self.cfg["max_new_tokens"], pad_token_id=self.tok.pad_token_id)
            kw.update(dict(do_sample=True, temperature=self.cfg["sc_temperature"], top_p=0.9, num_return_sequences=n) if sample else dict(do_sample=False))
            g = self.model.generate(**enc, **kw)
            width = enc["input_ids"].shape[1]
            outs += [self.tok.decode(g[j][width:], skip_special_tokens=True) for j in range(g.shape[0])]
        return outs

    def _encode(self, prompt, full, maxlen):
        pi = self.tok(self._chat(prompt, True), add_special_tokens=False)["input_ids"]
        fi = self.tok(self._chat(full, False), add_special_tokens=False)["input_ids"]
        pl = len(pi) if fi[: len(pi)] == pi else len(os.path.commonprefix([pi, fi]))
        fi = fi[:maxlen]
        return fi, min(pl, len(fi))

    def _sum_logp(self, fi, pl):
        """Completion log-probability, lm_head applied in 256-token chunks in float32."""
        ids = torch.tensor([fi]).to(self.model.device)
        c = self.model.get_base_model()
        h = c.model(input_ids=ids, use_cache=False).last_hidden_state[0, :-1]
        start = max(pl - 1, 0)
        h, tgt = h[start:], ids[0, 1:][start:]
        tot = torch.zeros((), dtype=torch.float32, device=ids.device)
        for s in range(0, h.size(0), 256):
            lg = c.lm_head(h[s : s + 256]).float()
            tot = tot + torch.log_softmax(lg, -1).gather(-1, tgt[s : s + 256, None])[:, 0].sum()
        return tot, int(tgt.numel())

    def _train_mode(self):
        self.model.train()
        self.model.gradient_checkpointing_enable()
        self.model.enable_input_require_grads()

    def train_sft(self, rows):
        self.tok.padding_side = "right"
        ex = [self._encode(r["messages"][:-1], r["messages"], self.cfg["max_seq_len"]) for r in rows]
        ex = [e for e in ex if e[1] < len(e[0])]
        random.Random(self.seed).shuffle(ex)
        ga = self.cfg["grad_accum"]
        steps = (len(ex) + ga - 1) // ga
        params = [p for p in self.model.parameters() if p.requires_grad]
        opt = torch.optim.AdamW(params, lr=self.cfg["sft_lr"])
        sch = torch.optim.lr_scheduler.LambdaLR(opt, lambda s: min(1.0, (s + 1) / 5) * max(0.0, 1 - s / max(1, steps)))
        self._train_mode()
        t, losses, acc, skipped = time.time(), [], 0.0, 0
        for st, (fi, pl) in enumerate(ex):
            try:
                tot, n = self._sum_logp(fi, pl)
                loss = -tot / max(1, n) / ga
                loss.backward()
                acc += loss.item()
            except self.OOM:
                skipped += 1
                opt.zero_grad(set_to_none=True)
                torch.cuda.empty_cache()
                self.log("SFT_OOM_SKIP", st, len(fi))
            if (st + 1) % ga == 0 or st + 1 == len(ex):
                torch.nn.utils.clip_grad_norm_(params, 1.0)
                opt.step()
                sch.step()
                opt.zero_grad()
                losses.append(acc)
                acc = 0.0
                if len(losses) % 10 == 0:
                    self.log("sft step", len(losses), "/", steps, "loss", round(sum(losses[-10:]) / 10, 4))
        self.model.gradient_checkpointing_disable()
        if not losses or any(x != x for x in losses):
            raise RuntimeError("SFT loss is empty or NaN")
        return {
            "examples": len(ex),
            "steps": len(losses),
            "oom_skipped": skipped,
            "seconds": round(time.time() - t),
            "loss_first10": round(sum(losses[:10]) / len(losses[:10]), 4),
            "loss_last10": round(sum(losses[-10:]) / len(losses[-10:]), 4),
        }

    def snapshot(self):
        return [p.detach().to("cpu", copy=True) for p in self.model.parameters() if p.requires_grad]

    def restore(self, snap):
        self.model.gradient_checkpointing_disable()
        with torch.no_grad():
            for p, s in zip((p for p in self.model.parameters() if p.requires_grad), snap):
                p.grad = None
                p.copy_(s.to(p.device))
        torch.cuda.empty_cache()

    def train_dpo(self, pairs, maxlen):
        """Precomputed reference log-probs (the SFT adapter), split backward, one graph in VRAM at a time."""
        self.tok.padding_side = "right"
        enc = []
        for d in pairs:
            c = self._encode(d["prompt"], d["prompt"] + d["chosen"], maxlen)
            r = self._encode(d["prompt"], d["prompt"] + d["rejected"], maxlen)
            if c[1] < len(c[0]) and r[1] < len(r[0]):
                enc.append((c, r))
        self.model.eval()
        with torch.no_grad():
            ref = [(self._sum_logp(*c)[0].item(), self._sum_logp(*r)[0].item()) for c, r in enc]
        self.log("dpo pairs", len(enc), "maxlen", maxlen, "ref logps done")
        self._train_mode()
        params = [p for p in self.model.parameters() if p.requires_grad]
        opt = torch.optim.AdamW(params, lr=self.cfg["dpo_lr"])
        beta, ga, t, losses, hits, acc = self.cfg["dpo_beta"], self.cfg["grad_accum"], time.time(), [], [], 0.0
        for st, ((c, r), (rc, rr)) in enumerate(zip(enc, ref)):
            with torch.no_grad():
                pr_v = self._sum_logp(*r)[0].item()
            pc = self._sum_logp(*c)[0]
            z = torch.tensor(beta * ((pc.item() - rc) - (pr_v - rr)))
            g = (beta * torch.sigmoid(-z)).item() / ga
            (-g * pc).backward()
            del pc
            pr = self._sum_logp(*r)[0]
            (g * pr).backward()
            del pr
            acc += (-torch.nn.functional.logsigmoid(z)).item() / ga
            hits.append(float(z > 0))
            if (st + 1) % ga == 0 or st + 1 == len(enc):
                torch.nn.utils.clip_grad_norm_(params, 1.0)
                opt.step()
                opt.zero_grad()
                losses.append(acc)
                acc = 0.0
                if len(losses) % 5 == 0:
                    self.log("dpo step", len(losses), "loss", round(sum(losses[-5:]) / 5, 4))
        self.model.gradient_checkpointing_disable()
        return {
            "pairs": len(enc),
            "max_len": maxlen,
            "steps": len(losses),
            "seconds": round(time.time() - t),
            "loss_last5": round(sum(losses[-5:]) / max(1, len(losses[-5:])), 4),
            "reward_acc_last40": round(sum(hits[-40:]) / max(1, len(hits[-40:])), 3),
        }
