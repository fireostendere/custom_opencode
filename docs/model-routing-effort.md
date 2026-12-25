# Role routing and reasoning effort

This document describes the provider-locked role stack used by the custom OpenCode V2 orchestration path.

## Provider invariant

The orchestration stack uses the existing Alibaba Cloud Token Plan provider ID `bailian-cli`.

| Role | Model | Provider |
| --- | --- | --- |
| planner | `qwen3.8-max` | `bailian-cli` |
| builder | `qwen3.7-plus` | `bailian-cli` |
| reader | `qwen3.8-flash` | `bailian-cli` |
| reviewer | `deepseek-v4-pro-0813` | `bailian-cli` |
| long horizon | `glm-5.2` | `bailian-cli` |

These roles must not silently fall back to OpenRouter, standalone DeepSeek, standalone Zhipu, or another gateway. OpenAI models remain on the existing official OpenAI provider when the user selects them directly.

The dedicated SOL profile uses the same provider boundary:

| Role | Model | Provider |
| --- | --- | --- |
| planner | `gpt-6.2-sol` | `openai` |
| builder | `gpt-6.2-sol` | `openai` |
| reader | `gpt-6-luna` | `openai` |
| reviewer | `gpt-6.2-astra` | `openai` |

Its trigger is `openai/gpt-6.2-sol-orchestrated`; ordinary Sol, Astra, and Luna selections remain direct.

The dedicated ASTRA profile also keeps all roles on official OpenAI:

| Role | Model | Provider |
| --- | --- | --- |
| planner | `gpt-6.2-astra` | `openai` |
| builder | `gpt-6.2-sol` | `openai` |
| reader | `gpt-6-luna` | `openai` |
| reviewer | `gpt-6.2-astra` | `openai` |

Its trigger is `openai/gpt-6.2-astra-orchestrated`.

The dedicated D&D profile is also OpenAI-only:

| Role | Model | Default effort |
| --- | --- | --- |
| narrator | `gpt-6-luna` | medium |
| complex/private narrator | `gpt-6-luna` | xhigh |
| exceptional gated narrator | `gpt-6.2-sol` | xhigh |
| boundary planner | `gpt-6-luna` | xhigh |
| boundary memory / reader | `gpt-6-luna` | low |

Its trigger is `openai/gpt-6-dnd-edition`. The selectable `dnd-narrator`
agent is primary and deny-first; it cannot use coding, shell, web or admin tools.
Only `#auto` is selectable for the D&D alias. Luna low/xhigh and Sol xhigh are
concrete internal routes; Sol additionally requires a hard scene classification.

Canonical environment overrides:

```bash
OPENCODE_PLANNER_MODEL=bailian-cli/qwen3.8-max
OPENCODE_BUILDER_MODEL=bailian-cli/qwen3.7-plus
OPENCODE_READER_MODEL=bailian-cli/qwen3.8-flash
OPENCODE_REVIEW_MODEL=bailian-cli/deepseek-v4-pro-0813
OPENCODE_LONG_HORIZON_MODEL=bailian-cli/glm-5.2
OPENCODE_ORCHESTRATED_MODEL=bailian-cli/qwen3.8-orchestrated
OPENCODE_SOL_ORCHESTRATED_MODEL=openai/gpt-6.2-sol-orchestrated
OPENCODE_SOL_BUILDER_MODEL=openai/gpt-6.2-sol-direct
OPENCODE_SOL_READER_MODEL=openai/gpt-6-luna-direct
OPENCODE_SOL_REVIEW_MODEL=openai/gpt-6.2-astra-direct
OPENCODE_ASTRA_ORCHESTRATED_MODEL=openai/gpt-6.2-astra-orchestrated
OPENCODE_ASTRA_BUILDER_MODEL=openai/gpt-6.2-sol-direct
OPENCODE_ASTRA_READER_MODEL=openai/gpt-6-luna-direct
OPENCODE_ASTRA_REVIEW_MODEL=openai/gpt-6.2-astra-direct
OPENCODE_DND_NARRATOR_MODEL=openai/gpt-6-luna-direct#low
OPENCODE_DND_COMPLEX_MODEL=openai/gpt-6-luna-direct#xhigh
OPENCODE_DND_EXCEPTIONAL_MODEL=openai/gpt-6.2-sol-orchestrated#xhigh
OPENCODE_DND_PLANNER_MODEL=openai/gpt-6-luna-direct#xhigh
OPENCODE_DND_MEMORY_MODEL=openai/gpt-6-luna-direct#low
OPENCODE_DND_READER_MODEL=openai/gpt-6-luna-direct#low
```

Routing is deterministic. `direct` preserves the exact user-selected provider/model. Managed profiles are pinned to their configured role/provider. Host load, games, GPU state, or availability of another inference endpoint do not change the selected model.

## Canonical effort

Runtime policy uses these provider-neutral labels:

`auto`, `minimal`, `low`, `medium`, `high`, `max`.

`max` is a semantic request for the strongest reasoning mode supported by the selected model/provider. It is not blindly forwarded as a literal API value.

Current Alibaba mappings used by the registry/config:

| Model | canonical low | canonical medium | canonical high | canonical max |
| --- | --- | --- | --- | --- |
| Qwen 3.8 Max / Flash | `low` | `medium` | `xhigh` | `xhigh` |
| Qwen 3.7 Plus | thinking 4096 | thinking 16384 | thinking 65536 | thinking 262144 |
| DeepSeek V4 Pro 0813 | provider `low` when explicitly selected; role default `high` | maps to high policy | `high` | `max` |
| GLM 5.2 | effective high | effective high | `high` | `max` |

Qwen 3.7 Plus intermediate thinking budgets are runtime effort policy. Its configured maximum thinking budget is 262144 tokens.

OpenCode V2 custom variants are used for concrete agent effort selection. Examples:

```text
bailian-cli/qwen3.8-flash#low
bailian-cli/qwen3.7-plus#medium
bailian-cli/qwen3.7-plus#high
bailian-cli/qwen3.7-plus#max
bailian-cli/deepseek-v4-pro-0813#high
bailian-cli/deepseek-v4-pro-0813#max
bailian-cli/glm-5.2#high
bailian-cli/glm-5.2#max
```

## Default orchestration

Normal coding should not start a swarm.

```text
normal implementation
  -> Qwen 3.7 Plus / medium

meaningful failed solution attempt
  -> Qwen 3.7 Plus / high

repeated stall / architectural contradiction
  -> Qwen 3.8 Max / high replanning

exceptional or critical reasoning
  -> Qwen 3.8 Max / canonical max
```

Broad mechanical reading uses Qwen 3.8 Flash / low and returns bounded findings rather than a full transcript.

Critical review uses Alibaba DeepSeek V4 Pro 0813 / max and is read-only. The reviewer receives the task, accepted plan, diff/changed files, test results and known limitations, not the builder's hidden reasoning transcript.

## Profiles

- `direct`: exact manual provider/model, no automatic replacement.
- `fast`: Qwen 3.8 Flash / low.
- `build`: Qwen 3.7 Plus / medium; Flash and Max are invoked only when policy requires them.
- `architect`: Max planner + Flash reader + Plus builder.
- `critical`: Max planner + Flash reader + Plus builder + DeepSeek reviewer.
- `research`: Max planner/synthesis + Flash research + DeepSeek contradiction check.
- `long-horizon`: Max planner + GLM executor + Flash reader + DeepSeek reviewer.
- `sol-orchestrated`: Sol planner/builder + Luna reader/reviewer.
- `sol-review`: hidden Luna read-only review route used by the SOL profile's automatic review.
- `dnd-edition`: restricted ODM narrator; Luna low by default, Luna xhigh/max for hard scenes, Sol xhigh only for exceptional long scenes, optional scoped RAG and boundary-only planner/memory.

## Configured subagents

Only the primary agent delegates: the template sets `experimental.subagent_depth: 1`. OpenCode 2.6 raised its own default to 2, which would let a builder start further paid subagents.

- `fast-reader`: Qwen 3.8 Flash / low, read-only.
- `role-builder`: Qwen 3.7 Plus / medium.
- `role-builder-high`: Qwen 3.7 Plus / high.
- `role-builder-max`: Qwen 3.7 Plus / max.
- `role-reviewer`: DeepSeek V4 Pro 0813 / high, read-only.
- `role-reviewer-max`: DeepSeek V4 Pro 0813 / max, read-only.
- `role-long-horizon`: GLM 5.2 / effective high.
- `role-long-horizon-max`: GLM 5.2 / max.
- `sol-fast-reader`: GPT-6 Luna / xhigh, read-only.
- `sol-role-builder`: GPT-6.2 Sol / medium.
- `sol-role-builder-high`: GPT-6.2 Sol / high.
- `sol-role-builder-max`: GPT-6.2 Sol / max.
- `sol-role-reviewer`: GPT-6.2 Astra / high, read-only.
- `sol-role-reviewer-max`: GPT-6.2 Astra / max, read-only.
- `dnd-narrator`: selectable primary Luna / low with only ODM, read-only D&D knowledge and game-skill access.
- `dnd-narrator-high` and `dnd-planner`: bounded Luna / xhigh roles; the manually selected `dnd-narrator-max` remains exceptional Sol 6.2 / xhigh. Auto routing tries Luna / max first.
- `dnd-memory`, `dnd-reader`: Luna / low, knowledge-only.

The `qwen3.8-orchestrated` catalog entry is a dedicated alias for the primary Qwen 3.8 Max orchestration session. The `orchestrated-qwen` plugin injects orchestration policy only for that alias, so ordinary direct Qwen 3.8 Max sessions remain native/direct.

The same plugin handles `gpt-6.2-sol-orchestrated` and `gpt-6.2-astra-orchestrated` and injects the corresponding orchestration policy only for those aliases. It never changes direct OpenAI model selections.

For `gpt-6-dnd-edition` the plugin injects only the stable game policy and
filters the tool surface. Ordinary OpenAI aliases and the SOL orchestrator keep
their existing prompts and tools.

## Handoff discipline

Reader handoff: summary, files, symbols/ranges, evidence, dependencies, uncertainties, recommended next actions.

Builder checkpoint: completed work, changed files, tests, failures, remaining work, architecture deviations.

Reviewer result: severity, finding, evidence/file/range, recommendation, confidence.

Full subagent transcripts should not be copied into the primary context. Large evidence should be stored as artifacts where the runtime supports it.

## Context and compaction

Runtime V3 uses native OpenCode durable compaction. Startup context is additionally routed through `bare|lite|normal|full` classes. `bare` skips custom engineering/Ponytail/plan and server repo/RAG enrichment; `lite` uses a compact execution kernel and a runtime envelope capped at 4k characters without semantic repo/RAG. Normal direct work uses `normal`; Qwen/SOL orchestration uses `full`; DnD Edition uses `bare`.

The custom preflight budget is model-aware and derives from the active model context window plus the profile `targetRatio`. A completed/requested compaction is tracked with token-growth gating so the runtime does not repeatedly request compaction on a short fixed timer.

Changing effort, moving between orchestration roles, or switching context class does not itself trigger compaction.

## Regression

Run:

```bash
python3 tests/model-routing-effort-smoke.py
python3 tests/dnd-edition-smoke.py
node tests/dnd-edition-ui-plugin-smoke.mjs
python3 tests/matrix.py --output /tmp/custom-opencode-matrix
```

The focused smoke verifies provider lock, role defaults, canonical effort translation, OpenCode V2 model variants, role agent refs, deterministic provider-pinned routing, and absence of the retired device-routing configuration.
