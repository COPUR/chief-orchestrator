# Agent tool homes: ~/.gemini, ~/.hermes, ~/.vagrant.d (read-only research, 9 Dec 2026)

Nothing in these folders was deleted. Sizes are `du` at research time. Rules live in `config/artifact-lifecycle.yaml`
(tests: `tests/unit/test_steward_agent_modules_units.py`); the module code is in `steward/modules/agent_scratch.py` and `agent_caches.py`.

## ~/.gemini (32.4 GiB)
| Path | Producer | Size | Class | Rule |
|---|---|---|---|---|
| `antigravity/brain/<conv>/scratch/<clone>` git-ignored outputs (`node_modules`, `.venv`, `__pycache__`, `.next`, `coverage`) | Antigravity agents cloning/installing/testing | ~14.3 GiB of 22.2 GiB scratch (224 dirs, 166 git clones) | regenerable | `agent_scratch_outputs` **auto**: PR closed/merged for that clone's repo+branch, or idle 3+ days; only paths `git check-ignore` confirms |
| whole scratch clones | same | 6.0 GiB clean+pushed (103), 2 dirty, 61 unpushed/no upstream | recoverable from remote only if pushed | `agent_scratch_clones` **approval**: clean, upstream ahead 0, no unpushed commit on any branch, no stash, no linked worktree, idle 14+ days; re-checked at delete time |
| `antigravity-browser-profile/{OptGuideOnDeviceModel, component_crx_cache, SODA*, GraphiteDawnCache, ...}` | Chromium of the browser agent | ~4.6 GiB (model 3.98) | regenerable, but a running browser may hold them | `agent_browser_cache` **approval**, idle 30+ days |
| `antigravity-browser-profile/Default` (cookies, logins) | browser agent | small | credentials | never (denylist) |
| `antigravity-ide/browser_recordings` | IDE browser agent | 0.23 GiB | evidence of runs | `agent_browser_cache` **approval** |
| `antigravity*/conversations/*.db`, `brain/*/.system_generated`, `.user_uploaded`, artifact `*.md`, `history/` | conversation history | ~2.8 GiB conversations + ~3.1 GiB other brain data | history Ali may need | `agent_history` **report-only**, denylisted |
| `oauth_creds.json`, `google_accounts.json`, settings | Gemini CLI / Antigravity login | tiny | credentials | never (denylist) |

## ~/.hermes
| Path | Producer | Size | Rule |
|---|---|---|---|
| `cache/pnpm` | pnpm store used by Hermes tools | 1.6 GiB | `tool_caches` **auto**, entries untouched 30+ days |
| `cache/uv` | uv cache | 0.26 GiB | `tool_caches` **auto**, 30+ days |
| `hermes-agent/`, `tools/` | the installed agent and its tools | rest | never (denylist; reinstall is not a cleanup) |
| `.env`, `auth.json`, `state.db`, `config*` | credentials, state | tiny | never |
| `sessions/`, `memories/`, `skills/` | history | small | `agent_history` report-only; skills denylisted |

## ~/.vagrant.d (5.6 GiB boxes)
| Path | Producer | Size | Rule |
|---|---|---|---|
| `boxes/<box>` | `vagrant box add` (VMware, March 2024) | fedora39-arm64 2.68, bionic64 1.77, precise64 1.2 GiB | `vagrant_boxes` **approval**: a box is a candidate only if no Vagrantfile-backed machine in the index references it (a stale index entry for a missing project does not count) |
| `data/machine-index`, `insecure_private_key`, `plugins.json`, `gems` | Vagrant | small | never (denylist). `vagrant global-status` hung on plugin init during research, so the index file is read directly |

## Proposed expected win
Auto rules free up to ~14.3 GiB (scratch outputs) + ~1.9 GiB (Hermes caches) with no human step; approval rules offer a further
~6.0 GiB clones, ~4.8 GiB browser caches, and unreferenced Vagrant boxes. Everything else stays untouched.

## Safety summary
Mandatory denylist (loader re-adds it even if the YAML is edited): credentials, `Default` browser profile, conversation history,
hermes-agent/tools/skills, vagrant keys/index/plugins. Clone deletion is allowed only through the `clone` kind in `Guard`.
