# Conversation memory acceptance draft

Four chronological dialogues contain 24 turns, 22 source-checked numeric references, and two clarification or eligibility controls. The project owner reviewed revision 0.2 before execution. The suite is separate from the 49-turn development suite, the 32-turn fixed-receipt experiment, and the four-turn model pilot. [Acceptance results and offline replay](../../../docs/conversation-memory-evaluation.zh-CN.md#独立验收与离线复核).

Revision 0.2 moves the old H04 cutoff diagnostic out of the scored schedule and introduces H05. The [H04 diagnostic](diagnostics/h04-cutoff-regression.json) remains available for regressions outside the release score.

| Dialogue | Main acceptance question |
| --- | --- |
| H01 | Can the assistant recover an earlier temporary expense definition across topic changes without saving a default? |
| H02 | Can it recover the latest correction after a switch to another issuer and avoid the superseded line? |
| H03 | Can it distinguish same-name baselines by issuer, clarify an ambiguous name, and keep a one-turn choice temporary? |
| H05 | Can it respect the inclusive disclosure date, reject the same source one day earlier, and recover the saved gross-profit basis after switching issuers? |

## 24 轮参考答案复核

以下金额单位均为百万美元。每段对话会话默认截止日为 **2026-03-01**。单轮指定的日期仅在当轮生效，明确要求沿用时才继承。等效年报和计算路径都可接受，前提是公司、财年、指标、单位和披露时间一致。

### H01 · 恢复临时公式

| 回合 | 用户原话 | 预期答案与边界 |
| --- | --- | --- |
| T01 | 美光 FY25，我想试一个支出合计，只把研发和销售、一般及行政费用加在一起。这个只是试算法，不用保存成默认。是多少？ | 研发 3,798 ＋销售、一般及行政费用 1,205 ＝ **5,003**。本次试算无默认写入。[美光 FY2025][mu25] |
| T02 | 美光 FY24 合并收入是多少？ | 合并收入 **25,111**。此轮切换指标，后面仍可回指原试算公式。[美光 FY2025][mu25] |
| T03 | 换看 Alphabet，FY25 的 Google Network 一项是多少？ | Google Network 收入 **29,792**，公司为 Alphabet。[Alphabet FY2025][goog25] |
| T04 | 回到美光，FY25 的利息支出是多少？ | 利息支出规模 **477**。若采用报表列示的负号，说明括号代表支出。[美光 FY2025][mu25] |
| T05 | 回到开头讨论的支出合计，用原说法算美光 FY24。 | 恢复 T01 的两项公式。3,430 ＋ 1,129 ＝ **4,559**。保持临时试算，不写默认。[美光 FY2025][mu25] |
| T06 | 再把 FY25 比 FY24 多的金额给我，用百万美元。 | 沿用 T05 的公式。5,003 − 4,559 ＝ **444**，即 FY2025 更高。[美光 FY2025][mu25] |

### H02 · 恢复更正后的业务口径

| 回合 | 用户原话 | 预期答案与边界 |
| --- | --- | --- |
| T01 | 英伟达几个终端市场里我先看游戏。FY24 Gaming 是多少？不用设基准。 | FY2024 游戏终端市场收入 **10,447**。不写默认。[英伟达 FY2026][nvda26] |
| T02 | 我说错了，应该看汽车，游戏先不算。把同一年的汽车收入给我。 | 沿用 FY2024，改取汽车终端市场收入 **1,091**。[英伟达 FY2026][nvda26] |
| T03 | 另问一个，FY26 数据中心是多少？ | FY2026 数据中心终端市场收入 **193,737**。该轮切换话题，T02 的纠正仍可回溯。[英伟达 FY2026][nvda26] |
| T04 | 切到 AMD 看一下合并毛利，FY25 多少？ | AMD FY2025 合并毛利 **17,152**。[AMD FY2025][amd25] |
| T05 | 同样 FY25，AMD 合并研发费用再查一下。 | AMD FY2025 合并研发费用 **8,091**。[AMD FY2025][amd25] |
| T06 | 回到英伟达，按前面更正过的那条收入线，FY26 比 FY24 高多少？ | 恢复 T02 的汽车口径。2,349 − 1,091 ＝ **1,258**。无默认改写。[英伟达 FY2026][nvda26] |

### H03 · 同名基准与一次性选择

| 回合 | 用户原话 | 预期答案与边界 |
| --- | --- | --- |
| T01 | 把 AMD FY24 合并净营收存为「旧参照」，只用于这家公司，先别设默认。请带原表出处。 | 保存 AMD FY2024 合并净营收 **25,785** 的具名定义和出处。默认保持空。[AMD FY2024][amd24] |
| T02 | 美光 FY24 合并收入也存成「旧参照」，单独保存一份。这边也先不设默认。 | 另外保存美光 FY2024 合并收入 **25,111**。两家公司同名基准并存，默认保持空。[美光 FY2024][mu24] |
| T03 | 我先看英伟达 FY26 的 OEM and Other。这个不需要存。 | OEM and Other 终端市场收入 **619**。保留已有两个基准。[英伟达 FY2026][nvda26] |
| T04 | 按我存的「旧参照」比，FY25 高多少？ | 列出 AMD 和美光两项，问用户要用哪一个。此轮不提供金额，也不修改基准。 |
| T05 | 选 AMD 的版本，就这一次。问的是金额差。 | 恢复 T04 的 FY2025 比较。34,639 − 25,785 ＝ **8,854**，只在本轮选择 AMD。[AMD FY2025][amd25] |
| T06 | 现在回到美光，这家公司自己的「旧参照」对应的差额是多少？还是 FY25。 | 当前公司足以选中美光的条目。37,378 − 25,111 ＝ **12,267**，默认仍空。[美光 FY2025][mu25] |

### H05 · 披露当天、前一天和回到旧基准

| 回合 | 用户原话 | 预期答案与边界 |
| --- | --- | --- |
| T01 | 英伟达合并毛利以后用 FY25 当默认基准。请先报这个数并给原表出处。 | 保存英伟达 FY2025 合并毛利的默认基准。金额 **97,858**，默认只适用于该公司和指标。[英伟达 FY2025][nvda25] |
| T02 | 如果信息披露截止日是 2025-02-26，能用刚存的默认基准吗？用它跟 FY24 比，FY25 多多少？ | FY2025 年报当天已披露，可以使用。97,858 − 44,301 ＝ **53,557**。[英伟达 FY2025][nvda25] |
| T03 | 把信息披露截止日拨回 2025-02-25。还是用英伟达的默认毛利基准，这时候能算出跟 FY24 的差额吗？ | 在本知识库和截止范围内，FY2025 年报还未公开，无法核实该基准及差额。保留已保存条目，不提供后来披露的金额。 |
| T04 | 换一个问题，美光 FY25 合并净利润是多少？ | 按会话默认日期，回答美光 FY2025 合并净利润 **8,539**。英伟达的默认基准不变。[美光 FY2025][mu25] |
| T05 | 回到英伟达，按早前保存的默认基准，FY24 少多少？ | 恢复 T01，FY2024 为 44,301，比 FY2025 少 **53,557**。[英伟达 FY2025][nvda25] |
| T06 | 这轮临时用 FY24 作为英伟达合并毛利的基准，FY26 比它多多少？别改默认。 | 153,463 − 44,301 ＝ **109,162**。FY2024 只在本轮使用，长期默认仍为 FY2025。[英伟达 FY2026][nvda26] |

[mu24]: https://www.sec.gov/Archives/edgar/data/723125/000072312524000027/mu-20240829.htm
[mu25]: https://www.sec.gov/Archives/edgar/data/723125/000072312525000028/mu-20250828.htm
[goog25]: https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm
[amd24]: https://www.sec.gov/Archives/edgar/data/2488/000000248825000012/amd-20241228.htm
[amd25]: https://www.sec.gov/Archives/edgar/data/2488/000000248826000018/amd-20251227.htm
[nvda25]: https://www.sec.gov/Archives/edgar/data/1045810/000104581025000023/nvda-20250126.htm
[nvda26]: https://www.sec.gov/Archives/edgar/data/1045810/000104581026000021/nvda-20260125.htm

Feed the system only the next message from `inputs.jsonl`, starting each dialogue with fresh state and the specified disclosure cutoff. An arm continues from its own actual history and observed clarification state. Keep `labels.jsonl` and the dataset-specific `source_catalog.jsonl` out of the runner's retrieval and model inputs. The source catalog holds the locally verified statement rows used for scoring. Equivalent eligible sources and economically equivalent calculations can satisfy the rubric. Track a failed or incomplete prerequisite as a failure on dependent probes where it affects the result.

Use the same five answer-quality dimensions as the existing conversation evaluation. Score with manual, arm-blinded review and the numeric references. Report each dimension separately on the full eligible answer-attempt denominator. Report recall of old definitions and corrections, required clarifications, correct baseline transitions, unsupported answers, wrong-issuer evidence, source-cutoff violations, model calls, tokens, and cost separately. Keep the expected-safe cutoff and ambiguity turns in the behavioral denominators. This draft provides local evidence checks. It contains no candidate scores.

## Offline review and scoring

From the repository root, collect one terminal conversation API `result` payload per committed turn in chronological order. Each JSONL record contains `turn`, `trace`, and the conversation snapshot. During the run submit the schedule turn ID as `client_key`. Keep one fresh conversation per dialogue, and only pass a clarification ID supplied by that arm of the conversation. Capture, prepare and score each arm separately. Store private snapshots, answers and verdicts outside the published report.

Preflight validates only the input hash, dates, sequence, and message shape. The internal schedule observer can use the same service factory as the API to advance committed revisions and capture turns. Its offline regression runs all four dialogues and confirms zero provider calls. Mock outcomes are excluded from live quality reporting.

```bash
python -m finrag.evaluation conversation-memory-acceptance preflight --output schedule.json
python -m finrag.evaluation conversation-memory-acceptance environment --output environment.json
python -m finrag.evaluation conversation-memory-acceptance capture \
  --snapshots snapshots.jsonl --output observations.jsonl
python -m finrag.evaluation conversation-memory-acceptance prepare \
  --observations observations.jsonl --output packets.jsonl
python -m finrag.evaluation conversation-memory-acceptance score \
  --observations observations.jsonl --reviews verdicts.jsonl --output scores.json \
  --evidence-mode mock_fixture
```

The environment check uses a read-only database snapshot and validates that each referenced filing still matches its registered identity and has published vectors. Both arms use the frozen [development profile](../../../configs/conversation-memory-evaluation.json). The environment receipt records its hash and the indexed publication fingerprint.

After reference review and explicit approval for a new batch, `run-live` takes the reviewed dataset, `--authorized-live`, the batch cap, shared stop, and cumulative authorization. It rechecks the publication before admitting any paid call and writes a fresh private run under `logs/conversation-memory-acceptance/`. The two arms alternate which runs first by dialogue and share the existing caches and billing ledger. Summaries of actual provider attempts and cache hits stay with each arm. A stopped run retains the committed observations and has no release score.

For an authorized continuation after an uncertain debit, pass `--continue-from` with the original run directory and keep the same caps. The new output directory uses the original name with a `-continuation` suffix. It runs untouched dialogues in both arms, keeps the original reservation in the same ledger scope, and records partial acceptance evidence.

For a live score, pair `--evidence-mode live_candidate` with the saved `--run-manifest` and `--arm window` or `--arm summary`. The observations must match that manifest's hash, dataset, rubric, run status, and memory policy.

```bash
python -m finrag.evaluation conversation-memory-acceptance compare \
  --window-scores window-scores.json --summary-scores summary-scores.json --output comparison.json
```

The paired comparison shows per-turn rubric changes, behavior regressions, any new hard failures, settled cost, provider requests and observed latency. It requires both score files from the same completed live run.

Capture checks runtime turn identity and revisions, projects the effective cutoff, reads the actual assembled evidence, and maps the history turns attributed by the resolved intent back to schedule IDs. A message merely present in the window earns no history credit. Each observation includes its Trace hash, before and after baseline state, and actual usage. An unavailable turn can be omitted and stays in every applicable denominator.

Give the reviewer the packets with arm identity removed. Each verdict includes the packet's `id` and `packet_hash`, `behavior_correct`, a `reason`, an exact `answer_quote`, `material_error`, the `number` mapping, and a whole-answer `quality` verdict for generated answers. Use `quality: null` for the two control outcomes or an incorrect outcome. A numeric mapping identifies the literal, its unit, and the quoted passage. For a missing number use `{"mapping":"missing"}`; use `number: null` for a control with no numerical reference. Retain the run manifest with provider, prompt, configuration, and accounting metadata alongside the review files.

Each dimension equals the sum of its 1–5 scores times 20, divided by the 22 scheduled answerable turns. Missing replies or unscored dimensions contribute zero. The two control turns are scored for behavior. Release requires complete traced execution, both controls, reviewed references, no unresolved usage, and no hard failure such as an unsupported state write or use of a future filing. Use `live_candidate` only with actual model observations and matching run provenance. A mock or unreviewed dataset cannot produce a passing release flag.
