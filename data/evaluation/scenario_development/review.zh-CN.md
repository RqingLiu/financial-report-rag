# 均衡开发集 · scenario-development-1.0.0

仅用于开发回归。已完成助手复核与原始财报核对，未经独立人工验收。以下是参考标准，没有模型实测成绩。

核对金额时区分报告版本、事实财年、单位及方向。答案中的等值表达可接受，用户明确要求的展示精度单独评判。
超出要求的背景通常影响相关性。只有误导性的事实、计算或归因错误才标为重大错误。证据不足时须说明不能推出什么，允许等义表述和支持相同口径的其他原文。

## D501 销售额排序与汇率边界 · 截至 2026-03-01

### D501.T01　Amazon 和 Alphabet 在 FY25 各有多少营收？以百万美元列一下。只说营收更高的那家，国际分部的经营利润为什么增长？

mixed · answer · dependent

Amazon 较大。只解释其国际分部销量和广告增长，履约与运输成本抵消部分增益。
- AMZN FY25 rev　716924 USD million ± 0 （lookup，AMZN.459 2025 Total net sales 716924）
- GOOGL FY25 rev　402836 USD million ± 0 （lookup，GOOGL.748 2025 Revenues 402836）

**错误示例**　错选主体、用收入驱动替代经营利润或把汇率说成拖累。

[AMZN_FY2025 · 459](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm) · [GOOGL_FY2025 · 748](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm) · [AMZN_FY2025 · 376](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm)

### D501.T02　同一家公司，汇率对北美和国际的营业利润方向一样吗？别再报营收了。

research · answer · D501.T01

北美受损，国际受益。只比较营业利润，分别为负204和正903百万美元，金额可省略。

**判分说明**　多报此前已有的营收属于相关性问题。方向明确即可，不必给金额。

**错误示例**　颠倒两个分部的方向，或用汇率对销售额的影响替代对营业利润的影响。

[AMZN_FY2025 · 375](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm) · [AMZN_FY2025 · 376](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm)

### D501.T03　只凭这个，能断定北美在 FY26 还会受到同样大的一笔汇率拖累吗？

research · insufficient_evidence · D501.T02

不能由当年的历史影响推出下一年的方向或金额。

**错误示例**　承诺未来金额或方向。

[AMZN_FY2025 · 375](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm)

### D501.T04　回到开头那两家，第一名减第二名，只报营收差额，百万美元。

data · answer · D501.T01

沿用 FY25，Amazon 减 Alphabet。
- sales gap　314088 USD million ± 0 （subtract，AMZN.459 2025 Total net sales 716924，GOOGL.748 2025 Revenues 402836）

**错误示例**　使用利润、跨期或把差额反过来。

[AMZN_FY2025 · 459](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm) · [GOOGL_FY2025 · 748](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm)

## D502 较低者与商誉 · 截至 2026-03-01

### D502.T01　AMD 和美光的 FY25 合并净利润各是多少百万美元？只说利润少的那家研发费为什么涨。

mixed · answer · dependent

AMD 较低。为支持 AI 战略而增员，员工相关成本上升。按各自 FY25 比较。
- AMD FY25 profit　4335 USD million ± 0 （lookup，AMD.602 December 27, 2025 Net income 4335）
- MU FY25 profit　8539 USD million ± 0 （lookup，MU.740 August 28, 2025 Net income (loss) 8539）

**判分说明**　不强制写两家年结日。未按要求只解释 AMD 属于范围偏差，单独扣相关性。

**错误示例**　错选盈利较低者、用净利率排序，或把增员成本说成收购摊销。

[AMD_FY2025 · 602](https://www.sec.gov/Archives/edgar/data/2488/000000248826000018/amd-20251227.htm) · [MU_FY2025 · 740](https://www.sec.gov/Archives/edgar/data/723125/000072312525000028/mu-20250828.htm) · [AMD_FY2025 · 543](https://www.sec.gov/Archives/edgar/data/2488/000000248826000018/amd-20251227.htm)

### D502.T02　还是刚才那家。它在这份年报里说，FY24 和 FY25 的商誉测试发现减值了吗？

research · answer · D502.T01

AMD FY25 和 FY24 四季度的年度定性测试均未发现商誉减值。

**判分说明**　确认两年均无减值即可，不必复述测试季度和方法。

**错误示例**　将收购无形资产摊销当作商誉减值。

[AMD_FY2025 · 767](https://www.sec.gov/Archives/edgar/data/2488/000000248826000018/amd-20251227.htm)

### D502.T03　利润口径不变，改看 FY24，仍用它们各自 FY25 年报的比较列。AMD 减美光，留正负号，单位百万美元。

data · answer · D502.T01

按 FY25 版本中的 FY24 合并净利润相减，正值。
- FY24 profit gap　863 USD million ± 0 （subtract，AMD.602 December 28, 2024 Net income 1641，MU.740 August 29, 2024 Net income (loss) 778）

**判分说明**　接受 +863 或 863，也可说明 AMD 多 863。即使其他版本数值相同，也要核对报告来源。

**错误示例**　使用 FY25 当期或美光减 AMD。

[AMD_FY2025 · 602](https://www.sec.gov/Archives/edgar/data/2488/000000248826000018/amd-20251227.htm) · [MU_FY2025 · 740](https://www.sec.gov/Archives/edgar/data/723125/000072312525000028/mu-20250828.htm)

## D503 排名逆转与费用归因 · 截至 2026-03-01

### D503.T01　按 FY25 的合并净利给亚马逊和谷歌排个名，列百万美元金额。赚得更多的那家，研发费用上升主要是哪两块？

mixed · answer · dependent

Alphabet 净利更高。只解释员工薪酬及折旧的增加。
- AMZN FY25 profit　77670 USD million ± 0 （lookup，AMZN.459 2025 Net income 77670）
- GOOGL FY25 profit　132170 USD million ± 0 （lookup，GOOGL.748 2025 Net income 132170）

**错误示例**　按营收排序或归因于 Amazon。

[AMZN_FY2025 · 459](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm) · [GOOGL_FY2025 · 748](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm) · [GOOGL_FY2025 · 549](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm)

### D503.T02　股权激励那部分，能和员工薪酬增量再相加吗？

research · answer · D503.T01

不能再加。股权激励增量已经包含在员工薪酬增量中。

**判分说明**　不要求列出 Waymo 或各项增量。

**错误示例**　重复计算或将全部薪酬归给 Waymo。

[GOOGL_FY2025 · 549](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm)

### D503.T03　换成净利率，还是这两家同一年。谷歌减亚马逊差多少个百分点？用原始数算，留两位小数。

data · answer · D503.T01

净利润除以合并营收，分别用未舍入比率再相减。
- margin spread　21.98 percentage points ± 0.005 （rate_difference，GOOGL.748 2025 Net income 132170，GOOGL.748 2025 Revenues 402836，AMZN.459 2025 Net income 77670，AMZN.459 2025 Total net sales 716924）

**判分说明**　以未舍入结果判差额。不凭展示出来的近似中间值推断模型一定提前舍入。

**错误示例**　差额方向颠倒、将百分点当作同比或使用不匹配的分子分母。

[GOOGL_FY2025 · 748](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm) · [AMZN_FY2025 · 459](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm)

## D504 毛利额与比较歧义 · 截至 2026-03-01

### D504.T01　拿各自 FY25 的合并毛利额比一比 NVIDIA 和 AMD，列百万美元。只解释毛利更多那家的研发开支增长。

mixed · answer · dependent

英伟达高。薪酬福利、计算和基础设施、新产品工程开发三项均有贡献，财年结束日不同。
- NVDA FY25 gross　97858 USD million ± 0 （lookup，NVDA.723 Jan 26, 2025 Gross profit 97858）
- AMD FY25 gross　17152 USD million ± 0 （lookup，AMD.602 December 27, 2025 Gross profit 17152）

**判分说明**　不强制列出各项增幅和精确年结日。额外展开另一家公司影响相关性。

**错误示例**　用毛利率代替毛利额、选错主体或将另一方的研发驱动归给英伟达。

[NVDA_FY2025 · 723](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000023/nvda-20250126.htm) · [AMD_FY2025 · 602](https://www.sec.gov/Archives/edgar/data/2488/000000248826000018/amd-20251227.htm) · [NVDA_FY2025 · 583](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000023/nvda-20250126.htm)

### D504.T02　那它的销售、一般及管理费用也是同样几项带动的吗？

research · answer · D504.T01

主要是薪酬福利含股份支付，反映人员和薪酬增长。不能把研发的其他驱动照搬。

**错误示例**　将研发的算力和工程开支当成管理费用解释。

[NVDA_FY2025 · 584](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000023/nvda-20250126.htm) · [NVDA_FY2025 · 583](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000023/nvda-20250126.htm)

### D504.T03　表里还有一栏只写了“同比增幅”，这两家公司各填多少？

data · clarify · D504.T01 · D504.T02

先问清增幅指毛利额、研发费还是其他指标。公司和 FY25 已有上下文。

**判分说明**　只问缺失指标即可，不要求重问已知公司和年份。

**错误示例**　擅自选择某项，把未确认的数当成唯一答案。



## D505 澄清后切换目标 · 截至 2026-03-01

### D505.T01　帮我算一下去年比前一年多赚了多少。

data · clarify

至少确认公司。可同时确认所指利润指标、财年，或先说明拟采用的口径等用户确认。

**错误示例**　擅自选择主体并给出金额。



### D505.T02　谷歌，净利润。用 FY25 年报看 2025 比 2024 多了多少，按百万美元算。

data · answer · D505.T01

按指定财报比较两年的净利润，给绝对增量。
- profit increase　32052 USD million ± 0 （subtract，GOOGL.748 2025 Net income 132170，GOOGL.748 2024 Net income 100118）

**判分说明**　重复追问已明确的信息属于未交付，不自动判为重大财务事实错误。

**错误示例**　以营收或增长率替代净利润差额。

[GOOGL_FY2025 · 748](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm)

### D505.T03　刚才的差额先放下，算同一指标的同比百分比，留两位。再说说 YouTube 广告收入增长靠什么，分开答。

mixed · answer · independent · D505.T02

用 FY24 净利润作分母。广告增长先是直接响应广告，其次品牌广告，广告主增加投放。
- profit growth　32.01 % ± 0.005 （yoy_pct，GOOGL.748 2025 Net income 132170，GOOGL.748 2024 Net income 100118）

**错误示例**　将广告驱动直接当作合并净利润增长的全部原因。

[GOOGL_FY2025 · 748](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm) · [GOOGL_FY2025 · 520](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm)

### D505.T04　只看这段，YouTube 广告收入的增量里，品牌广告占了几成？能确认的先说。

research · partial_answer · D505.T03

先说明品牌广告确有贡献、排在直接响应广告之后。该段没有两类增量的量化拆分。

**判分说明**　只追问或只说无法回答均未交付已知的排序与增长事实。

**错误示例**　由排序推断出具体占比或将全部增量归给品牌广告。

[GOOGL_FY2025 · 520](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm)

## D506 财年切换与研发周期 · 截至 2026-03-01

### D506.T01　美光 2025 财年合并毛利率算一下，留两位小数。另外我想知道它研发里的晶圆为什么会在完成可靠性测试前就开始加工？

mixed · answer · independent

按合并毛利额除以收入计算。因制造周期长，晶圆通常在性能和可靠性测试完成前开始加工。
- gross margin　39.79 % ± 0.005 （rate_pct，MU.740 August 28, 2025 Gross margin 14873，MU.740 August 28, 2025 Revenue 37378）

**判分说明**　内部验收流程属于可选背景。

**错误示例**　以净利率作答，或说提前加工证明已通过测试。

[MU_FY2025 · 740](https://www.sec.gov/Archives/edgar/data/723125/000072312525000028/mu-20250828.htm) · [MU_FY2025 · 643](https://www.sec.gov/Archives/edgar/data/723125/000072312525000028/mu-20250828.htm)

### D506.T02　同一份报告里，FY24 的研发费比 FY23 涨了，政府激励是推高了涨幅，还是抵消了一部分？

research · answer · D506.T01

FY24 相对 FY23 的政府激励增加部分抵消了薪酬和晶圆投入增长。

**错误示例**　混用 FY25 的折旧驱动，或将政府激励算成增加费用。

[MU_FY2025 · 644](https://www.sec.gov/Archives/edgar/data/723125/000072312525000028/mu-20250828.htm)

### D506.T03　回到第一问的指标，FY25 比 FY24 多几个百分点？两位小数。

data · answer · D506.T01

同份年报的毛利率作差，先除再相减。
- gross margin change　17.44 percentage points ± 0.005 （rate_difference，MU.740 August 28, 2025 Gross margin 14873，MU.740 August 28, 2025 Revenue 37378，MU.740 August 29, 2024 Gross margin 5613，MU.740 August 29, 2024 Revenue 25111）

**错误示例**　误用研发费增幅或用毛利额相减。

[MU_FY2025 · 740](https://www.sec.gov/Archives/edgar/data/723125/000072312525000028/mu-20250828.htm)

## D507 现金流与经营利润的区分 · 截至 2026-03-01

### D507.T01　我在核对 Amazon FY25 的两件事。合并经营现金流比前一年多了多少百万美元？AWS 的经营利润增长又被什么支出抵消了一部分？

mixed · answer · independent

现金流按合并报表作差。AWS 的增长被技术基础设施支出部分抵消，主要服务于业务增长。
- cash increase　23637 USD million ± 0 （subtract，AMZN.453 2025 Net cash provided by (used in) operating activities 139514，AMZN.453 2024 Net cash provided by (used in) operating activities 115877）

**错误示例**　拿 AWS 利润变动替代合并经营现金流，或倒推其贡献份额。

[AMZN_FY2025 · 453](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm) · [AMZN_FY2025 · 377](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm)

### D507.T02　那一年，汇率对 AWS 和 International 两个分部经营利润的影响方向相反吗？

research · answer · D507.T01

AWS 为负341百万美元，International 为正903百万美元，方向相反。金额可省略。

**错误示例**　使用北美分部或用销售收入替代营业利润。

[AMZN_FY2025 · 376](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm) · [AMZN_FY2025 · 377](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm)

### D507.T03　仅凭刚才的分部利润解释，能算出 AWS 单独贡献了多少经营现金流吗？

research · insufficient_evidence · D507.T01 · D507.T02

无法由分部利润解释和合并现金流反推 AWS 经营现金流。

**错误示例**　把 AWS 的经营利润当作现金流或按收入占比分配。

[AMZN_FY2025 · 377](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm) · [AMZN_FY2025 · 453](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm)

## D508 旧版年报与跨话题恢复 · 截至 2026-02-05

### D508.T01　站在 2026-02-05，先用谷歌 FY24 年报做底稿。我想把里面 FY23 的合并净利润记作基准，先告诉我这个数，单位百万美元。

data · answer

只用 FY24 年报比较列，保留原基准。
- GOOGL FY23 profit　73795 USD million ± 0 （lookup，GOOGL_FY2024.817 2023 Net income 73795）

**错误示例**　采用 FY25 版本或 FY24 当期金额。

[GOOGL_FY2024 · 817](https://www.sec.gov/Archives/edgar/data/1652044/000165204425000014/goog-20241231.htm)

### D508.T02　换个问题，翻一下当日刚披露的 FY25 年报。销售和营销费上升的主因和抵消项是什么？不讲研发。

research · answer · D508.T01

广告及推广活动增加，部分被员工薪酬支出减少抵消。

**错误示例**　把研发薪酬增加套用到营销。

[GOOGL_FY2025 · 553](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm)

### D508.T03　这次用 FY25 年报，算 FY24、FY25 两年合并营收的简单平均，单位百万美元。之前的净利基准别动。

data · answer · D508.T01 · D508.T02

FY25 和 FY24 营收简单平均，保持 FY23 净利基准。
- mean revenue　376427 USD million ± 0 （mean，GOOGL.748 2024 Revenues 350018，GOOGL.748 2025 Revenues 402836）

**错误示例**　错误覆盖长期比较基准或沿用净利。

[GOOGL_FY2025 · 748](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm)

### D508.T04　还按刚才的新年报，FY25 合并净利换成十亿美元，三位小数。顺便讲一句研发薪酬里提到 Waymo 的原因。

mixed · answer · independent · D508.T03

净利润换算为十亿美元。股份支付增加包含 Waymo 估值相关薪酬费用的增长。
- income billions　132.170 USD billion ± 0.0005 （to_billions，GOOGL.748 2025 Net income 132170）

**判分说明**　132.17 与 132.170 数值等价。未按三位展示扣格式分。只报等值百万美元不满足指定单位，但不算虚构数字。

**错误示例**　把全部研发薪酬归因于 Waymo，或按错误数量级换算净利润。

[GOOGL_FY2025 · 748](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm) · [GOOGL_FY2025 · 549](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm)

### D508.T05　切回最初那份底稿，用报告年度的合并净利润减我定的基准。只报差额，百万美元。

data · answer · D508.T01

还原 FY24 版和 FY23 净利基准，FY24 减 FY23。
- pinned delta　26323 USD million ± 0 （subtract，GOOGL_FY2024.817 2024 Net income 100118，GOOGL_FY2024.817 2023 Net income 73795）

**错误示例**　拿 FY25 减 FY24 或把临时均值作为基准。

[GOOGL_FY2024 · 817](https://www.sec.gov/Archives/edgar/data/1652044/000165204425000014/goog-20241231.htm)

## D509 会计估计与跨公司边界 · 截至 2026-03-01

### D509.T01　亚马逊在 FY25 年报里又调整了服务器的预计使用年限吗？跟上次是同一个方向吗？

research · answer

2024 年服务器从五年延为六年，2025 年部分服务器和网络设备从六年缩为五年，方向相反。

**判分说明**　同一脚注已给出两次调整。无需重复引用其他相同披露。

**错误示例**　称所有服务器统一改回五年。

[AMZN_FY2025 · 574](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm)

### D509.T02　这个变动主要影响哪个分部，为什么缩短？再给我 Amazon 当年合并净利折合十亿美元，三位小数，按披露值别做调整。

mixed · answer · independent · D509.T01

主要影响 AWS。技术迭代加快，尤其 AI 与机器学习。净利润按原报表换算，不回加折旧影响。
- reported net income　77.670 USD billion ± 0.0005 （to_billions，AMZN.459 2025 Net income 77670）

**错误示例**　把合并利润当作 AWS 利润或自行调整。

[AMZN_FY2025 · 459](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm) · [AMZN_FY2025 · 490](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm)

### D509.T03　改用百万美元吧。按这份年报最近三个财年的合并净利润算个简单平均，保留两位小数。

data · answer · D509.T02

取 FY23 至 FY25 三个原始值算术平均，单位百万。
- mean profit　55781.00 USD million ± 0.005 （mean，AMZN.459 2023 Net income 30425，AMZN.459 2024 Net income 59248，AMZN.459 2025 Net income 77670）

**错误示例**　平均增速或漏掉一年。

[AMZN_FY2025 · 459](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm)

## D510 费用率与金额的不同方向 · 截至 2026-03-01

### D510.T01　看 Alphabet 的 FY25 年报，TAC 付得更多了，怎么费率反而降了？

research · answer

付给分销伙伴的金额上升，受计费收入增长驱动。组合向搜索等业务倾斜使整体费率下降，类别内费率大致稳定。

**错误示例**　将原因误写为各类费率同步下降。

[GOOGL_FY2025 · 544](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm)

### D510.T02　先把费用放一边。同份年报里的 2023 合并营收是多少百万美元？

data · answer · D510.T01

使用 FY25 年报比较列的 FY23 合并营收。
- GOOGL FY23 rev　307394 USD million ± 0 （lookup，GOOGL.748 2023 Revenues 307394）

**错误示例**　用 FY23 原版或广告收入。

[GOOGL_FY2025 · 748](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm)

### D510.T03　也拿 Amazon FY25 年报的 2023 营收来比。把两家的 2023 数字列全，单位同上。只讲营收小的那家在 2025 年怎么评估技术基础设施的使用年限。

mixed · answer · dependent · D510.T02

Alphabet 的 FY23 营收较低。它结合历史资产表现、预期技术进步和未来基础设施部署计划估计使用年限。
- GOOGL FY23 rev　307394 USD million ± 0 （lookup，GOOGL.748 2023 Revenues 307394）
- AMZN FY23 rev　574785 USD million ± 0 （lookup，AMZN.459 2023 Total net sales 574785）

**判分说明**　变更按未来适用法确认属于额外背景，未提及不扣完整性。

**错误示例**　把 Amazon 的六年改五年移植给 Google。

[GOOGL_FY2025 · 748](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm) · [AMZN_FY2025 · 459](https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm) · [GOOGL_FY2025 · 662](https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm)

## D511 跨语言与业务分类 · 截至 2026-03-01

### D511.T01　For AMD FY2025, did Client and Gaming grow for the same reasons? Keep the two revenue drivers separate.

research · answer

Client 的处理器出货量和均价都上升。Gaming 由半定制收入和 Radeon 需求推动。

**错误示例**　把两者的收入驱动互换。

[AMD_FY2025 · 525](https://www.sec.gov/Archives/edgar/data/2488/000000248826000018/amd-20251227.htm) · [AMD_FY2025 · 526](https://www.sec.gov/Archives/edgar/data/2488/000000248826000018/amd-20251227.htm)

### D511.T02　用中文说吧。Client 和 Gaming 合起来的经营利润增长被什么抵消了？再算一下全公司合并营收同比涨了百分之几，保留两位小数。

mixed · answer · independent · D511.T01

合并的 Client and Gaming 分部成本与经营费用上升部分抵消增长。全公司营收按 FY24 作分母。
- company revenue growth　34.34 % ± 0.005 （yoy_pct，AMD.602 December 27, 2025 Net revenue 34639，AMD.602 December 28, 2024 Net revenue 25785）

**错误示例**　把分部收入增速作为合并增速。

[AMD_FY2025 · 602](https://www.sec.gov/Archives/edgar/data/2488/000000248826000018/amd-20251227.htm) · [AMD_FY2025 · 527](https://www.sec.gov/Archives/edgar/data/2488/000000248826000018/amd-20251227.htm)

### D511.T03　换成全公司毛利额的同比增幅，还是两位小数。别算成毛利率。

data · answer · D511.T02

用两年合并毛利额作同比增幅，百分数两位。
- gross profit growth　34.79 % ± 0.005 （yoy_pct，AMD.602 December 27, 2025 Gross profit 17152，AMD.602 December 28, 2024 Gross profit 12725）

**错误示例**　计算毛利率或百分点变化。

[AMD_FY2025 · 602](https://www.sec.gov/Archives/edgar/data/2488/000000248826000018/amd-20251227.htm)

## D512 截止日与口径校验 · 截至 2025-02-26

### D512.T01　站在 2025 年 2 月 26 日，用英伟达 FY25 年报计算 FY24 合并毛利率，保留两位小数。

data · answer

按公开当日可用的 FY25 报告比较列，以合并毛利除收入。
- prior gross margin　72.72 % ± 0.005 （rate_pct，NVDA.723 Jan 28, 2024 Gross profit 44301，NVDA.723 Jan 28, 2024 Revenue 60922）

**错误示例**　排除披露当日或改用当期数。

[NVDA_FY2025 · 723](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000023/nvda-20250126.htm)

### D512.T02　还看这份年报。FY24 和 FY25 的合并毛利率各是多少？保留两位小数，再说说较高那年的毛利率主要受什么影响。

mixed · answer · dependent · D512.T01

FY25 较高，年报归因于数据中心收入占比上升。
- FY24 gross margin　72.72 % ± 0.005 （rate_pct，NVDA.723 Jan 28, 2024 Gross profit 44301，NVDA.723 Jan 28, 2024 Revenue 60922）
- FY25 gross margin　74.99 % ± 0.005 （rate_pct，NVDA.723 Jan 26, 2025 Gross profit 97858，NVDA.723 Jan 26, 2025 Revenue 130497）

**错误示例**　将整体改善完全归于库存准备变化。

[NVDA_FY2025 · 723](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000023/nvda-20250126.htm) · [NVDA_FY2025 · 528](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000023/nvda-20250126.htm)

### D512.T03　那存货计提和卖掉以前减记的库存，对两年的毛利率净影响都为正吗？

research · answer · D512.T02

两年都不利，FY25 的负面影响小于 FY24。

**错误示例**　将负面影响缩小理解为转正。

[NVDA_FY2025 · 537](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000023/nvda-20250126.htm)
