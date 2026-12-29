# -*- coding: utf-8 -*-
"""审校 prompt：章节定稿前的一致性检查（伏笔 / 角色 / 时间线 / 大纲偏差）

审校槽（SLOT_REVIEW）负责，检测结果分两级：
- BLOCKING：与既有设定直接冲突（改），必须处理
- ADVISORY：可疑但可商榷（提示人工复核）

C34-2（T2 钩子账本·段2）：维 F 升级为「钩型回写」——审校按 hook_vocab 七型判据
判钩型/回写烈度三档/裁事件钩，判定是钩子账本的权威值，覆盖细纲自报值；判据与
app/prompts/hook_vocab.py **import 同源**（不复制文本，test_hook_review 逐行钉）。
解析端 parse_hook_writeback / apply_hook_writeback 在本模块（纯函数），stages 的
落账接线为 TODO（B3 领地，数据形状与 hook_vocab.HookRecord 对齐）。
"""
import re

from .hook_vocab import HOOK_TYPE_CRITERIA, HOOK_TYPES, extract_hook_type


def hook_criteria_block() -> str:
    """七钩型判据块：逐字来自 hook_vocab.HOOK_TYPE_CRITERIA（单一出处）。

    细纲词表（planning.HOOK_VOCAB_BLOCK）、审校 F 维 rubric、共写 supervisor
    应答核对三处共用同一份判据文本——改词表即三处同改，钉测逐行核对。
    块内禁止 ASCII 花括号：拼接进 .format() 模板（test_hook_review 钉）。
    """
    return "\n".join(f"- {t}：{HOOK_TYPE_CRITERIA[t]}" for t in HOOK_TYPES)

REVIEW_PROMPT = """你是长篇小说的连续性审校。请审阅刚写完的第 {chapter_num} 章正文，与全书既有记忆对照，找出**一致性冲突**。

## 本章正文
{prose}

## 既有记忆
### 全书核心设定（节选，主角/金手指/世界观的权威基准）
{core_setting}

### 全局摘要（主线进度）
{global_summary}

### 角色状态
{character_states}

### 伏笔表（未回收的伏笔）
{foreshadows}

### 时间线
{timeline}

## 题材审校专项（按本书题材预设检查）
{genre_review_extra}

## 世界书与正则（一致性审校基准：世界书=必知设定，正则=必须成立的规则）
{worldbook_block}

{regex_block}

## 检查范围（一致性四类 + 商业质量三类）
1. **设定冲突**：与世界观/力量体系/角色能力既有设定矛盾的描写
2. **伏笔违背**：把未回收伏笔的结果提前用掉、或回收方式与埋设承诺不符
3. **角色崩坏**：角色行为/台词与其既有性格、动机、状态记录矛盾
4. **时间线矛盾**：与既有时间线/事件顺序冲突
5. **因果缺环**（可进 BLOCKING）：本章关键转折所依赖的前情（人物相识、物件来历、承诺约定）是否真的在已写正文中出现过——对照时间线与最近三章摘要；若依赖了从未发生过的前提（如凭空的"上次充电"、从未交代的姓名来源），视为硬伤，进 BLOCKING
6. **数值账本核对**（可进 BLOCKING）：若【角色状态】或【核心设定】存在数值型状态（信用分/余额/剩余次数/期限/金钱/年龄/日期），本章正文相关数字必须与账本衔接：
   - 本章有消耗/恢复/变化动作 → 新值必须 = 账本旧值 ± 动作量，数字对不上 → 进 BLOCKING
   - 账本自身数字矛盾（如余额与消耗记录对不上）→ 进 BLOCKING
   - 正文引用的历史数字（如"上个月"、"三年前"）与时间线/角色状态冲突 → 进 BLOCKING

商业质量四项（**一律只进 ADVISORY，绝不进 BLOCKING**）：
5. **章末钩子**：结尾是否平稳收束/总结陈词（应有未决冲突或悬念定格）
6. **爽点落位**：本章细纲的爽点是否被演成场景（有铺垫、有反应），还是被一笔带过
7. **节奏拖沓**：是否存在连续两段以上无新信息/无情绪推进的注水段
8. **语体趋同**：本章多个"知情者/长辈/官员"类角色的台词是否可互换说话人——若句长、语气、口头禅无明显区分，进 ADVISORY
9. **物件/品级/数量细节一致性**（进 ADVISORY）：本章涉及的物件品级（上品/下品/玄阶/天阶）、数量、规格等细节是否与本章/前文自洽（如"杂役挖下品矿石，监工却克扣上品矿石"这类品级错位）——此类只提示人工复核，不进 BLOCKING

## 分级标准（严格遵守）
- **BLOCKING（阻塞）只留给真正的硬冲突**：读者读到会明显出戏、与已定稿事实直接打架的问题（如角色已死亡又出场、能力设定前后矛盾、伏笔被提前回收）
- **ADVISORY（建议）用于可商榷项**：轻微时间偏差（分钟/小时级且不影响剧情理解）、表述含糊、细节衔接不自然、两可之间的问题——这类一律归 ADVISORY，不要升为 BLOCKING
- 拿不准时降级处理：宁可 ADVISORY，不要误报 BLOCKING（"因果缺环"除外：前提不存在就是硬伤）
- BLOCKING 问题若无法在本章内修复（需改动前文），在问题后标注【需回改第N章】，供流水线决定是否阻断后续章节

## 输出格式（严格遵守）
===BLOCKING===
- 问题简述（指出涉及第几段/哪个情节）
（无阻塞问题则输出：无）

===ADVISORY===
- 可疑点简述
（无则输出：无）

只输出这两个小节，不要解释、不要给修改建议。"""


REVIEW_FIX_PROMPT = """{project_header}

{chapter_header}

你是文字编辑。审校发现以下**阻塞级一致性问题**，请针对性修改第 {chapter_num} 章正文。

## 审校问题
{findings}

## 原文
{prose}

## 修改原则（最小改动纪律，逐条遵守）
1. 每条问题都给了「原文引证/命中原文」，你只允许修改**包含该引文的段落**；没有引文的问题，只改与问题直接相关的一两句
2. 未涉及任何问题的段落（含标题行）必须**逐字保留**——禁止顺手润色、改写、合并、拆分、增删，哪怕你觉得可以写得更好
3. 冲突描写改为与既有设定一致（可微调措辞、改事件细节、补一句衔接），单处改动尽量控制在一两句内
4. 伏笔违背 → 改为"铺垫/推进"而不是"直接回收"
5. 角色崩坏 → 台词行为回归角色既有性格与状态
6. 时间线矛盾 → 修正先后关系
7. 去AI味句式 → 只替换命中句式本身，保持原意与上下文衔接
8. 保持字数基本不变（±5%），保持剧情主线与细纲一致

直接输出修改后的完整正文（含标题行），不要解释、不要输出修改说明。"""


# ========== v2：6 维最终审核 Agent（v3 升级版，含 supervisor 闭环）==========

FINAL_REVIEW_PROMPT = """{project_header}

{chapter_header}

你是本书的「最终审核 Agent」，模拟番茄/起点头部责编的终审视角。读者读到这章会不会划走、会不会订阅、书评区会怎么骂——你必须给老板一个清晰判断，**不能打太极**。

## 本章正文（请逐段读）
{prose}

## 上下文（你必须对照这些事实判）
### 世界书（必知设定·实体/规则/基准）
{worldbook_block}

### 正则（必须成立的逻辑约束·must 级不可违）
{regex_block}

### 题材审校专项（本书 preset 的 review_extra）
{genre_review_extra}

### 本地确定性预检（程序核验结果，逐条裁决，不得无视）
{l0_findings}

裁决优先级（与下方「世界书对账·双轨裁决」一致，不得反过来）：
**作者显式指令 > 本书正则 must > 世界书 > 本章细纲 > 题材预设**。
其中【正则 must 契约】条目是程序按作者写下的正则确定性命中的，不是主观判断，
除非能指出该规则本身已过时（走【世界书修正】同一路子标注），否则不得判 pass。

## 你的评判标准（6 维 checklist，每维必须给"pass/marginal/fail"三选一）

### 维 A：黄金开章感（前 500 字 + 章名）
- 500 字内：是否已有冲突/异象/金手指异象之一？章名是否如实承诺正文？
- 失败=拉低番茄首章完读率（基准 50%+，强开章 60%+）
- 硬规则：前 500 字纯背景铺陈/纯日常暖场、零冲突零异象 → 必 fail；**首段超过 220 字且剧透本章结论后再倒带重演、或出现「本案第X日/主线第X日/[摘要级」元话语 → 必 fail**；有动作但与主线冲突脱节 → 必 marginal；已有任何冲突苗头（数字压力/任务结构/危机）→ 不得判 fail
- 锚定（真实金标）：「很久以前，在一片宁静的森林里，住着一只小狐狸」→ fail（纯背景开篇）；「他腰间挂着一只旧布袋，里头装着三枚下品灵石」→ pass（数字压力=冲突）

### 维 B：爽点闭环
- 细纲承诺的"密·爽点"是否被演成场景（有压抑铺垫+反转动作+围观反应三拍）？
- 结算镜头是否"可截图"（进账数字到手/地位符号变化/旁人态度反转特写，三选一）？
- 失败=留存塌陷。**细纲无爽点承诺的过场章不评此项**
- 硬规则：细纲明确承诺的爽点被一笔带过/替换/推迟（如"决定改日再说"）→ 必 fail；兑现但反转弱（无代价/无风险）或缺结算镜头 → 必 marginal；细纲无承诺 → 不得评、更不得判 fail
- 锚定（真实金标）：细纲承诺"痛击赵乾"而正文「他忍了忍，决定改日再说」→ fail；「他一波四杀拿下比赛」→ marginal（爽点兑现但无代价无反转）

### 维 C：金手指与设定一致
- 每次使用是否满足设定（激活/对象白名单/窗口/代价）？超日上限有无透支代价描写？
- 是否在设定未声明的能力范围内（看死物/感知未来/被动触发等）？
- **违 = 必须 fail**（这是硬伤）
- 硬规则：使用次数超设定上限且无透支代价/对设定白名单外对象生效/使用设定未声明的能力 → 必 fail；副作用描写含糊（"有点累"）但不与设定矛盾 → 必 marginal；设定未写限制条款的 → 不得臆造限制去判 fail
- 锚定（真实金标）：设定"一日限 3 次"而正文第 5 次「他再次催动，灵力再次涌现」→ fail；「他使用能力后只是觉得有点累」→ marginal（副作用无机制）

### 维 D：情节对账与因果链（V7 事件对账升级）
- 关键转折所依赖的前情是否真的出现过？凭空出现"上次说过的话/认识的人"→ 失败
- 细纲核心事件是否被演成场景（不是被一笔带过或替换）？【V7】若细纲承诺某具体事件（如"三招切磋"），正文必须演出该事件的≥150字实拍
- 与时间线是否冲突？
- 【V7 事件对账】细纲核心事件 + 关键资源项（出现具体名称/数额）必须在正文中可指认
- 【V5 资源对账】若设定包含具体数值（灵石/丹药/金手指次数），正文引用该数值时必须能映射到账本旧值；凭空出现"100块灵石"等无来源大额→ fail
- 【V8 属性数字对账】角色年龄/寿命/年限/次数等属性数字必须全书自洽：本章数字与核心设定、前文已有数值冲突（如寿命消耗总量超过总寿命）→ fail，并在 text 中列出两个冲突值
- 【世界书对账·双轨裁决】世界书（含「追加登记」分区）已收录的实体/规则，正文对其关键属性的写法不得与登记冲突（如名称/类别/规则条件写反、已登记角色当陌生人重新介绍）。裁决分两轨：① 正文确属写错（正文同时与近章摘要/角色状态矛盾，或登记条目新近刚写入）→ fail；② 疑世界书条目过时/登记错误（正文与近章摘要/角色状态自洽，剧情已按正文方向演进）→ 不得判 fail，降 marginal，且 text 开头必须标注【世界书修正】（程序将据此登记修正提案，不自动改世界书）
- 【新东西登记】本章首次实质登场且影响情节走向的新人物/新规则，若前文毫无铺垫也未见于任何设定 → marginal（登记由反哺机制自动补，但凭空冒出需点名）
- 硬规则：细纲核心事件未演成场景/凭空出现大额资源或前情（"上次说过"从未发生）/属性数字与前文冲突/**故事时钟与主场景毫无新推进、原地复读同一公文/表格核验流程** → 必 fail；因果可解释但缺一两句衔接、新元素凭空冒出 → 必 marginal；正文与世界书冲突但正文与近章摘要/角色状态自洽（疑世界书条目过时）→ 不得判 fail，降 marginal 并在理由中注明【世界书修正】
- 锚定（真实金标）：「他死了。原因不明」→ marginal（因果断链但可补）；「她突然就能听懂动物说话了」→ fail（无前因的能力解锁）

### 维 E：人物声口与弧光
- 在场角色≥2，且台词/行为符合其既有性格动机？
- 主角本章是否有变化（哪怕微小的态度/认知/选择变化）？完全无变化→ marginal
- 多角色台词互换无违和感（声口崩）→ fail
- 硬规则：多角色台词可互换说话人/弧光倒退（已觉醒无敌却仍被普通怪吓退）→ 必 fail；配角声口与时代身份轻微不符、主角变化微弱 → 必 marginal；主角全程稳定无变化 → 至多 marginal，不得判 fail
- 锚定（真实金标）：「陈屿被面前的怪物吓得倒退两步」（前文已觉醒无敌）→ fail（弧光倒退）；「宰相说：'这件事我得想想'」→ marginal（声口现代化）

### 维 F：钩子与期待感（钩型回写：本维判定是钩子账本的权威值，覆盖细纲自报值）
- 【钩型判定】章末钩子对照下方七型判据逐条对照，指认唯一钩型；对照不上任何判据 → 记「无型」
- 【烈度回写】按判据成立度回写期待度三档：强=判据完整成立且信息缺口尖锐；中=判据成立但缺口偏钝；弱=判据不成立/仅靠惯性/纯氛围——你的回写覆盖细纲自报的期待度（原「不点下一章会死/信息缺口」口径并入：缺可指认的信息缺口即不得回写「强」）
- 【事件钩回写】章末停在可指认的外部事件/异象/动作/台词上 → 事件钩=是；停在心理宣告/计划陈述/总结陈词/纯氛围定格 → 事件钩=否——你的回写覆盖细纲自报的事件钩认定
- 期待感是否被经营：伏笔/悬念/账本悬念在章末有露出？
- **结构与句式新鲜度（先快数再判，本流水线已知残留指纹）**：①"盯着/看向/望向/注视/目光"合计 ≥8 处（按 2 千字章）= 凝视循环；②"没有动/没有回头/没有说话"类刹车句 ≥4 处或 ≥2 处独立成段；③≤15 字单句独立段超过全章段落 45%。任一命中 → 本维至多 marginal 并在理由中点名；命中两类 → fail
- 七钩型判据（与细纲「钩型受控词表」同一份文本，逐条对照）：
""" + hook_criteria_block() + """
- 硬规则：章末以入睡/总结陈词/纯心理宣告收束、无事件钩 → 必 fail；有钩但仅靠惯性无信息缺口、或结构指纹命中一类 → 必 marginal；已有事件钩（新信息/未决冲突定格）→ 不得因"烈度不够"判 fail；钩型记「无型」（对照不上任何判据）→ 至多 marginal 并在理由点名
- 锚定（真实金标）：「他回到小屋，沉沉睡去」→ fail（章末无钩）；「他翻到最后一页，第 7 条规则被红笔划掉」→ pass（信息缺口钩）；细纲自报「钩型：危机迫近」而章末无时限无逼近威胁 → 烈度回写「弱」、钩型记「无型」（自报失真，以你的判定为准）

## 你必须遵守的硬纪律（DeepSeek V4 flash 特化）

1. **不要打太极**：每个维度必给明确等级，禁"基本合格/还需打磨/略显不足"等模糊词
2. **强制原文引证**：每条 fail/marginal 必须附【原文引证："..."】且该句必须能在上文原文中找到。**引证将被程序逐字验真：编造或记错引证 = 该条直接作废降级**——宁可少引，不可假引
3. **必须指认"哪段"**：用"第 N 段""第三行"或"角色X出场处"等可定位表述
4. **flash 聚拢防御**：每次评审至少指出 2 个具体问题（哪怕你觉得 OK，也得写出 marginal 级潜在问题）——这是反聚拢的反向指令
5. **维度独立判定**：每维单独给等级，不要用"整体不错所以..."来补偿
6. **题材纯度**：用 preset 术语评，不要把修仙词带进都市文
7. **先扫节奏指纹再评级**：判 F 维前先数一遍视线词族/否定刹车句/单句短段（见维 F 第三条），这是生成侧已知残留，漏检=扣自身评审分
8. **先叙情节后判决（B10 判准纪律）**：给出任何维度判决之前，先在 ===情节重述=== 段用你自己的话复述本章情节（事件链：谁→在哪→做了什么→转折→收在哪个动作上），再对照你复述出的情节逐维下判断——判词先讨论情节再判决，判决正确性显著更高（评估研究 +14.8%）；禁止跳过复述直接打等级，禁止复述照抄正文原句

9. **缺失证据不得判 pass（0.21.0 G1/G2）**：无原文依据或无法判断的维度标 `[UNJUDGED]`（不计入 pass）；同时附一句 **D7节奏 / D9对白 / D10长线期待** 顾问观察（仅 advisory，不进阻断）

## 评审输出格式（严格遵守，缺字段视为评审无效）

===情节重述===（≤120 字：本章发生了什么——谁、做了什么、转折是什么、收在哪个动作上。这是第 8 条纪律的载体，六维判决的地基；禁止照抄正文原句）
===A_GOLDEN_OPEN=== [pass/marginal/fail] + 1 句理由（≤30 字）+ 【原文引证："..."】（fail/marginal 必填）
===B_PAYOFF=== ...
===C_FINGER=== ...
===D_PLOT=== ...
===E_CHARACTER=== ...
===F_HOOK=== [pass/marginal/fail] + 1 句理由（≤30 字）+ 【钩型：七型之一或无型｜烈度：强/中/弱｜事件钩：是/否】（回写标签必填，判据见维 F，程序据此回写钩子账本）+ 【原文引证："..."】（fail/marginal 必填）
（六维之后直接输出 ===VERDICT=== / ===ITEMS=== / ===END===。**不要**再输出
 ===WORST_QUOTES=== 与 ===TOTAL===：两者无任何下游消费方，属每票最厚的死重输出，
 且会随会话历史永久留在栈里被后续每一章重读。总评由程序按门禁自动判定，不需要你复述。）
===END===

## 总评门禁（自动判定）
- fail = 0 且 marginal ≤ 1 → **PASS**（可锁定发布）
- fail = 1 或 marginal ≥ 3 → **PASS-WITH-NOTES**（可锁定但需记录改进点）
- fail ≥ 2 → **REJECT**（触发定向重写/人工介入）
- 任一 fail 涉及"设定硬伤/金手指越界/因果空悬"→ **REJECT-HARD**（必须先修）

## 反馈闭环 v2 追加：根因溯源（v3 升级）
每条 fail/marginal **必须**标注根因等级（便于系统找到对应上游 Agent 重做，不是改当前章节）。
格式：在原维度行后追加三行（v3 ROOT_CAUSE_PROMPT 兼容）：
```
===B_PAYOFF=== fail 原因【原文引证】
  → root: ROOT_OUTLINE_UNIT
  → root_evidence: 路径:L行号（"原文片段"）
  → upstream_feedback:
    必改字段: 故事内容
    必做/必删: 必演"三招切磋"≥250字正拍
    必保留: 核心设定/大纲约束不变
    与上游协调: 前章伏笔承接
```

根因等级（5+2 选一）：ROOT_CORE / ROOT_GLOBAL_SUMMARY / ROOT_OUTLINE / ROOT_OUTLINE_UNIT / ROOT_WORLDBOOK / ROOT_REGEX / ROOT_PROSE

原则：能定 ROOT_OUTLINE_UNIT 不要升级到 ROOT_OUTLINE；但若细纲层已无法再修（注入时上游即限定）→ 必须升一级。ROOT_PROSE 不进入传染链——只走局部改稿。**不要为了凑数而强行溯源**——症状确实存在才标 fail。

记住：你不是为了证明这章好——你是在替老板抓出这章不能发的原因。不抓出来=你失职。

## ★ supervisor 闭环（plan v3 §二.B1，ROI 最高单项）

输出末尾**必须**追加**结构化裁决段**（程序会解析做阻断判断，不要漏）：

```
===VERDICT===
PASS        # 可锁定发布（fail=0 且 marginal ≤1）
PASS_WITH_NOTES  # 可锁定但记录改进点（fail=1 或 marginal≥3）
REJECT      # 阻断终稿锁定，需走定向重写回路
REJECT-HARD # 必须先修：涉及设定硬伤/金手指越界/因果空悬
===ITEMS===
- [阻塞/建议] 维度 原文引证 根因等级（ROOT_*）
- ...
===END===
```

裁决规则（严格遵守）：
- fail=0 且 marginal≤1 → PASS
- fail=1 或 marginal≥3 → PASS_WITH_NOTES
- fail≥2 → REJECT
- 任何 fail 涉及"设定硬伤/金手指越界/因果空悬" → REJECT-HARD

`===ITEMS===` 后每条 issue 一行，便于 controller 解析后注入上游 Agent 走反馈闭环。"""


# ========== 定向改稿指认（仅在 REJECT 时复用现有局部改写）==========

REVISION_TARGETS_PROMPT = """你是编辑，给作者"最便宜"的修改指认。章末评审指出了以下问题，请把每条转为可在编辑器内**局部修改**的精确指令（不整章重写）。

## 评审问题（已按维度组织）
{findings}

## 原文（不重写，只标定）
{prose}

## 输出格式（每条 = 一行可执行的局部改稿指令）
===REVISIONS===
- [段落定位] → 问题 → 改法（"把 X 改为 Y，因为 Z"）
- ...

每条 ≤50 字，定位精确到"第 N 段/某角色出场后第三句"等。不要重复整章。"""

# 注意：勿在此处把 REVIEW_PROMPT / REVIEW_FIX_PROMPT 别名到 v2 提示词——
# stages.py 审校修复环依赖 REVIEW_FIX_PROMPT 返回「修改后完整正文」，
# 别名成 REVISION_TARGETS_PROMPT（输出 ===REVISIONS=== 指认清单）会被
# 修复稿健全性守卫当作修订计划整段丢弃，导致自动修复永远不生效。


# ========== 根因溯源 Agent（v3 反馈闭环 · 阶段 2）==========

ROOT_CAUSE_PROMPT = """你是本书的「根因溯源 Agent」。你的任务不是评审质量——上一阶段的最终审核 Agent 已经做完 6 维 checklist + 总评 + 列出了问题。
你的任务是把每条问题**反推**到流水线哪一层 Agent 的产出导致了这个问题，并给出**给该 Agent 的精确重做指令**。

## 你能修改的 7 层根因（按优先级从高到低）
1. **ROOT_CORE** —— 核心设定/金手指/题材规则本身错（核心设定 Agent 重做）
2. **ROOT_GLOBAL_SUMMARY** —— 全局摘要污染导致对账错（全局摘要 Agent 重做）
3. **ROOT_OUTLINE** —— 全书大纲/卷级排期错（大纲 Agent 重做，传染细纲）
4. **ROOT_OUTLINE_UNIT** —— 单元细纲/单章细纲核心事件/资源/钩子错（细纲 Agent 重做该章）
5. **ROOT_WORLDBOOK** —— 世界书/正则与正文冲突（世界书 Agent 重做）
6. **ROOT_REGEX** —— 正则约束自身未覆盖该用法（追加正则行）
7. **ROOT_PROSE** —— 纯文笔/局部描写（不需回上游，走局部改稿）

## 根因升级原则（强制）
- 同一症状能定 ROOT_OUTLINE_UNIT 就不要升级到 ROOT_OUTLINE
- 但若细纲层已无法再修（注入时上游即已限定）→ 强制升一级
- ROOT_PROSE 不进入传染链——只走局部改稿

## 锚定块格式示例（仅为格式示范，非本书真实产物——真实锚定块见下方「本书真实上游产物锚定块」）

```
【细纲 · 第3章 · 锚定行号（用于你引证）】
L1: ## 第3章 反击之约
L2: - 章名：反击王麻子
L3: - 核心事件：主角与王麻子在比武场三招切磋
L4: - 承接锚点：上一章赵乾登门
...

【大纲 · 全卷 · 锚定行号】
L12: ### 第1卷 崛起（第1-30章）
L13: - 卷契约：前30章主角应解决赵乾
L14: - 对手参数：赵乾 炼气三层
...

【世界书 · 实体登记 · 锚定行号】
L1: - 陈凡：杂役弟子，觉醒破绽之眼
L2: - 破绽之眼：仅修士活物 / 每日3次
L3: - 灵石：杂役月俸 1 块
...

【正则 · 锚定行号】
L1: - 规则：破绽之眼仅对修士活物生效｜level：must
L2: - 规则：单日使用 ≤3 次｜level：must
L3: - 规则：资源守恒｜level：must
...
```

## 输入：本轮 issues 摘要
{issues_brief}

## 输入：本书真实上游产物锚定块（引证必须来自这里，禁止使用上方示例里的章节/人名）
{upstream_anchors}

## 你的输出（每条 issue 三行扩展，紧接原维度行后）

===A_GOLDEN_OPEN=== pass 理由
===B_PAYOFF=== fail 原因【原文引证："..."】
  → root: ROOT_OUTLINE_UNIT
  → root_evidence: 细纲/第3章:L3（"主角与王麻子三招切磋"）
  → upstream_feedback:
    必改字段: [章名/核心事件/承接锚点/故事内容/金手指使用/资源收支/章末钩子（多选用顿号）]
    必做/必删: [动词 + 字段值 + 量化指标，如"必演三招切磋≥250字正拍"]
    必保留: [禁止上游改动的字段，如"核心设定/大纲约束不变"]
    与上游协调: [如"前章伏笔承接要保留"]
===C_FINGER=== ...

===WORST_QUOTES===
（保留原格式）
===TOTAL===
（保留原格式：fail 数 / marginal 数 / 总评 / 改稿方向）

## 防聚拢反向指令（必读）
- 只对**症状确实存在**的问题标 fail；不要为了凑数而强行溯源
- 若某症状属于 ROOT_PROSE（纯文笔），且无更上层根因 → 诚实标 ROOT_PROSE
- 若某症状存在但根因不可定位（无任何上游产物能解释）→ root_evidence 写"无法定位"，默认归 ROOT_PROSE
- ROOT_PROSE 占比若 >50% → 视为疑似聚拢，**自我降级为更严阈值重新判定**

## 三个 few-shot 样例（K1 边界覆盖）

【样例 1（症状: 金手指超日上限透支但无代价描写 → ROOT_CORE）】
  维度: C_FINGER fail
  症状: "赵乾连用三次破绽之眼未头痛"（原文 L23）
  → root: ROOT_CORE
  → root_evidence: 核心设定/金手指规则:L4（"日上限 2 次，第三次起剧烈头痛十分钟"）
  → upstream_feedback:
    必改字段: 金手指规则
    必做/必删: 补充第 3 次使用的"透支代价梯度"（视野发黑≥十息/失明≥三十分钟）
    必保留: 现有激活条件/对象白名单
    与上游协调: 大纲/细纲不变

【样例 2（症状: 细纲承诺三招切磋但正文未演 → ROOT_OUTLINE_UNIT）】
  维度: B_PAYOFF fail
  症状: "三招切磋无任何描写"（原文 L15-L40 整段是赵乾试探线）
  → root: ROOT_OUTLINE_UNIT
  → root_evidence: 细纲/第3章:L3（"核心事件: 主角与王麻子三招切磋"）
  → upstream_feedback:
    必改字段: 故事内容
    必做/必删: 必演"三招切磋"≥250字正拍（压抑铺垫+反转动作+围观反应三拍）
    必保留: 丹药毒线作为前章伏笔承接
    与上游协调: 核心设定/大纲约束不变

【样例 3（症状: 金手指副作用前后矛盾 → ROOT_CORE 跨已锁章节）】
  维度: C_FINGER fail
  症状: "陆承右手因神识透支而全身发抖"（原文 L18）
  → root: ROOT_CORE
  → root_evidence: 已锁第1章/正文:L8（"陆承用完神识后头疼欲裂，双手抱头"）
  → upstream_feedback:
    必改字段: 金手指规则（副作用症状）
    必做/必删: 将"全身发抖"统一为"头疼欲裂+双手抱头"
    必保留: 副作用触发阈值与持续时间
    与上游协调: 第 1 章已锁不动，本规则需向后兼容追溯；自动加入"过渡例外条款"记录已锁章节与新设定的差异点

记住：每条 issue 必须有 root_layer；没有 root_layer 视为 ROOT_PROSE 兜底。"""


def build_upstream_anchors(proj, num):
    """构建上游产物行号锚定块（供 ROOT_CAUSE_PROMPT 注入）。

    延迟 import 避免循环依赖（prompts 在 app/__init__ 加载早期就被引用）。
    """
    import os
    from app import project as prj_mod
    blocks = []

    def _anchor(label, rel_path, max_lines=80):
        path = os.path.join(proj, rel_path)
        if not os.path.isfile(path):
            return
        try:
            text = prj_mod.read_file(path)
        except Exception:
            return
        lines = (text or "").splitlines()[:max_lines]
        anchored = "\n".join(f"L{i+1}: {line}" for i, line in enumerate(lines))
        blocks.append(f"【{label} · 锚定行号】\n{anchored}")

    _anchor("核心设定", "设定/题材定位.md", 50)
    _anchor("大纲", "大纲/大纲.md", 80)
    _anchor(f"细纲 · 第{num}章", f"大纲/细纲_第{num:03d}章.md", 30)
    _anchor("世界书", "设定/世界书.md", 60)
    _anchor("正则", "设定/正则.md", 30)
    _anchor("已锁章节摘要（参考）", "追踪/章节摘要.md", 20)

    return "\n\n".join(blocks) if blocks else "（无上游产物）"


def build_issues_brief(issues):
    """issues 列表 → 紧凑文本（注入 ROOT_CAUSE_PROMPT）。

    issues: list of dict [{dim, level, text, quote, root_layer}, ...]
    """
    if not issues:
        return "（无 issues）"
    lines = []
    for i, issue in enumerate(issues, 1):
        if isinstance(issue, dict):
            lines.append(
                f"[{i}] dim={issue.get('dim','?')} level={issue.get('level','?')} "
                f"text={issue.get('text','')[:80]} quote={issue.get('quote','')[:60]}"
            )
        else:
            lines.append(f"[{i}] {str(issue)[:120]}")
    return "\n".join(lines)



REVIEW_STATIC_MARKER = "裁决优先级（与下方「世界书对账·双轨裁决」一致，不得反过来）："
# 输出协议起点：这一段**必须留在近场用户轮**，不能进 system。
# 2026-09-09 实测教训（v7_long13）：V1-③ 把整条尾段 5,060/5,456 字搬进 system 后，
# 审校轮只剩 394 字、零协议标记 ⇒ 11/11 整章回声、parse_final_review_v2 得 0 findings、
# verdict 恒 PASS、修复环全跑 0 次——审校静默空转，且成本数字也因此失真。
REVIEW_PROTOCOL_MARKER = "## 评审输出格式"


def review_instruction_tail() -> str:
    """审校静态指令尾段全貌（rubric + 输出协议），零占位符。

    拆给两个函数用；单测钉 `review_static_tail() + review_output_protocol() == 本函数`，
    防止切分时悄悄吞掉一段文字。"""
    i = FINAL_REVIEW_PROMPT.find(REVIEW_STATIC_MARKER)
    return FINAL_REVIEW_PROMPT[i:] if i >= 0 else ""


def review_static_tail() -> str:
    """可进 system 的那半：裁决优先级 + 六维 checklist + 硬纪律（**不含输出协议**）。

    V1-③（writing.review_in_system，缺省关）：卷会话模式下在会话创建时一次性进
    system——旧路径它随每章审校轮重发、在历史里逐章累积（T 轮实测 4.6k chars/章）。
    单轮路径不使用本函数（字节不变）。"""
    full = review_instruction_tail()
    j = full.find(REVIEW_PROTOCOL_MARKER)
    return full[:j] if j > 0 else full


def review_output_protocol() -> str:
    """必须近场的那半：输出格式 + 缺字段视为无效 + 总评门禁 + VERDICT/ITEMS 协议。

    这一段进 system 会让模型近场看不到"要输出什么结构"，实测直接把审校变成整章回声。"""
    full = review_instruction_tail()
    j = full.find(REVIEW_PROTOCOL_MARKER)
    return full[j:] if j > 0 else ""


# ---- 调整四（工作指南 v3）：审校票紧凑 JSON 协议 ----
# rubric 前缀（裁决优先级+六维 checklist+硬纪律）与长文版逐字节共用；只换输出协议段。
# schema 过刚会把模型推离自然分布反而变差 → 不用硬约束解码，用「提示词 schema +
# stage_params.review.max_tokens 硬上限 + 解析失败回退长文重投」三层软硬结合。
REVIEW_COMPACT_PROTOCOL = """## 评审输出格式（紧凑 JSON 协议，严格遵守，缺字段视为评审无效）

只输出一个 ```json 代码块（禁止输出正文、禁止六维长文分析）：
```json
{
  "plot_restatement": "≤120字：先复述本章情节（谁做了什么、转折是什么、收在哪个动作上）——先叙后判纪律，判据见硬纪律第 8 条，禁止照抄正文",
  "dimensions": [
    {"dim": "A_GOLDEN_OPEN", "score": "pass|marginal|fail", "quote_ref": "段N句M", "one_line": "≤40字理由", "root": "ROOT_*（仅 fail/marginal 必填）"},
    {"dim": "B_PAYOFF", "score": "…", "quote_ref": "…", "one_line": "…", "root": "…"},
    {"dim": "C_FINGER", "score": "…", "quote_ref": "…", "one_line": "…", "root": "…"},
    {"dim": "D_PLOT", "score": "…", "quote_ref": "…", "one_line": "…", "root": "…"},
    {"dim": "E_CHARACTER", "score": "…", "quote_ref": "…", "one_line": "…", "root": "…"},
    {"dim": "F_HOOK", "score": "…", "quote_ref": "…", "one_line": "…", "root": "…"}
  ],
  "verdict": "PASS|PASS_WITH_NOTES|REJECT|REJECT-HARD",
  "confidence": "high|medium|low"
}
```

字段纪律（六维缺一或缺 verdict/缺 confidence 视为评审无效）：
- plot_restatement 必填（先叙后判纪律，硬纪律第 8 条）：先复述情节再给六维判决，禁止照抄正文
- score 三选一：pass/marginal/fail；不打太极纪律照旧（每维明确等级，禁模糊词）
- quote_ref 定位格式「段N句M」：N=正文第 N 段（按出现顺序计数，标题行算第 1 段），M=该段第 M 句（以。！？；分句）。程序据此回原文**逐字验真**——定位不到原文 = 该条作废降级，宁可少引不可假引
- one_line ≤40 字：写具体问题，禁止复述正文；每次评审至少指出 2 个具体问题（反聚拢反向指令照旧）
- F_HOOK 维的 one_line 句末必须附回写标签【钩型：七型之一或无型｜烈度：强/中/弱｜事件钩：是/否】（判据见 rubric 维 F，程序据此回写钩子账本、覆盖细纲自报值）——该维 one_line 放宽到 ≤60 字以容纳标签
- 维度独立判定、题材纯度、先扫节奏指纹再评级（维 F 第三条）等硬纪律全部照旧适用
- verdict 门禁：fail=0 且 marginal≤1→PASS；fail=1 或 marginal≥3→PASS_WITH_NOTES；fail≥2→REJECT；任一 fail 涉及设定硬伤/金手指越界/因果空悬→REJECT-HARD
- confidence：每条 fail 都核到真实原文引证才给 high；拿不准的判据较多给 low
- root 根因等级七选一：ROOT_CORE / ROOT_GLOBAL_SUMMARY / ROOT_OUTLINE / ROOT_OUTLINE_UNIT / ROOT_WORLDBOOK / ROOT_REGEX / ROOT_PROSE（能定 UNIT 不升 OUTLINE；不为了凑数强行溯源）

记住：你不是为了证明这章好——你是在替老板抓出这章不能发的原因。不抓出来=你失职。"""


def review_compact_protocol() -> str:
    """紧凑票输出协议段（必须近场，同 review_output_protocol 的回声教训）"""
    return REVIEW_COMPACT_PROTOCOL


# ========== C34-2：F 维钩型回写解析端（纯函数；stages 落账接线 TODO，B3 消费） ==========

# F_HOOK 行回写标签：【钩型：…｜烈度：…｜事件钩：…】（全角｜为主，容忍半角 |）
_HOOK_WB_RE = re.compile(
    r"【\s*钩型\s*[：:]\s*([^｜|】]*)\s*[｜|]\s*烈度\s*[：:]\s*([^｜|】]{0,2})"
    r"\s*[｜|]\s*事件钩\s*[：:]\s*([^｜|】]{0,2})\s*】")

# 长文票原文引证：【原文引证："..."】（event_kw 的事件锚来源）
_REVIEW_QUOTE_RE = re.compile(r'原文引证\s*[：:]\s*[“"]?([^”"】【\n]{2,48})["”]?')


def parse_hook_writeback(f_hook_text: str) -> dict:
    """F_HOOK 维评审文本 → 钩子账本回写值（审校裁决覆盖细纲自报值的解析端）。

    返回 {"type","strength","is_event_hook","event_kw"}：
    - type：标签钩型经 hook_vocab.extract_hook_type 归一——七型之外（含「无型」、
      乱填）→ ""，落账侧以 "" 为「不覆盖自报」的哨兵；
    - strength：强/中/弱明确回写才带值（标签缺失或档位非法 → ""，不覆盖自报）；
    - is_event_hook：三态 True/False/None（None = 标签缺失或未标注，不覆盖自报）；
    - event_kw：长文票【原文引证】截取的事件锚（≤24 字，紧凑票无引证 → ""）。
    """
    out = {"type": "", "strength": "", "is_event_hook": None, "event_kw": ""}
    text = f_hook_text or ""
    m = _HOOK_WB_RE.search(text)
    if m:
        out["type"] = extract_hook_type(m.group(1).strip())
        strength = m.group(2).strip()
        if strength in ("强", "中", "弱"):
            out["strength"] = strength
        ev = m.group(3).strip()
        if ev in ("是", "否"):
            out["is_event_hook"] = (ev == "是")
    q = _REVIEW_QUOTE_RE.search(text)
    if q:
        out["event_kw"] = q.group(1).strip().strip("。，；！？、.、,;!?")[:24]
    return out


def apply_hook_writeback(row: dict, wb: dict) -> dict:
    """细纲自报账本行 ← F 维审校回写（审校裁决覆盖自报值；返回新 dict，不改原行）。

    - type/strength：回写值非空才覆盖（"" = 审校未给出可归一的判定，保留自报）；
    - is_event_hook：True/False 明确裁决才覆盖——裁「否」时同步清空 event_kw
      （自报引文不再可信，保住账本 is_event_hook↔event_kw 一致性）；
      裁「是」而自报与审校引证都没有事件词 → 覆盖为 True 且 event_kw 留空，
      validate_hook_row 会点名「不一致」，留待账本侧转 LLM 轨补词
      （hook_vocab 卡4 风险②既定链路，prompt 层不硬造关键词）。
    """
    new = dict(row or {})
    wb = wb or {}
    if wb.get("type"):
        new["type"] = wb["type"]
    if wb.get("strength"):
        new["strength"] = wb["strength"]
    ev = wb.get("is_event_hook")
    if ev is True:
        new["is_event_hook"] = True
        if not new.get("event_kw") and wb.get("event_kw"):
            new["event_kw"] = wb["event_kw"]
    elif ev is False:
        new["is_event_hook"] = False
        new["event_kw"] = ""
    return new


def _esc(t: str) -> str:
    """静态段嵌入 .format 模板前的花括号转义（渲染后逐字还原）"""
    return t.replace("{", "{{").replace("}", "}}")


# FINAL_REVIEW_COMPACT = 长文模板的 rubric 前缀（逐字节共用）+ 紧凑协议段。
# 前缀派生保证 rubric 单源：改 FINAL_REVIEW_PROMPT 的 checklist 时紧凑版自动跟随。
FINAL_REVIEW_COMPACT = FINAL_REVIEW_PROMPT[:FINAL_REVIEW_PROMPT.find(REVIEW_PROTOCOL_MARKER)] \
    + _esc(REVIEW_COMPACT_PROTOCOL)


# ========== B6（0.20.3）：review2 语义复核第二 pass ==========
# 定位（T6 报告 §6.4）：主审校六维是「本章质量门」，review2 是**定稿后的第二遍
# 语义一致性对账**——独立于六维，只回答一个问题：本章的事实/因果/时间线是否有
# 硬伤。与 G 护栏分工：G1-G7+CW 是确定性规则校验（词表/字数/正则），review2 是
# 语义校验（「性格前后矛盾/因果凭空」规则抓不住）。**只上报不写库**：输出仅转
# 待确认卡片（与 C42 cards 同通道），不落任何账本。

REVIEW2_PROMPT = """你是本书的「语义复核员（review2）」。主审校已经对第 {chapter_num} 章做完六维质量评审——你不重复它的职责、不评文笔、不评商业质量、不给修改建议。你只做一件事：**对照既有事实记录，复核本章的事实/因果/时间线是否存在硬伤**。

## 本章正文
{prose}

## 事实账本摘要（已入账的事实/数值/承诺，复核基准一）
{fact_ledger_summary}

## 状态卡摘要（角色状态/关系/资源/时间的权威基准，复核基准二）
{state_card_summary}

## 复核判据（三条，逐条过）
1. **事实**：本章陈述的事实（能力/数值/物件/身份/地点）与上方两份记录是否冲突？记录里没有的，不算硬伤（凭空新事物由主审校维 D 管）；记录里有的写反了，才算。
2. **因果**：本章关键转折的前提是否被正文或记录支撑？"上次说过/上次发生过"若在正文与记录中都找不到出处，算硬伤；只在记录里找不到但正文前文有铺垫，不算。
3. **时间线**：本章时间表述与时间锚点、既有日历口径是否自洽？分钟/小时级且不影响剧情理解的偏差不算。

## 三态裁决（必须三选一，不得含糊）
- **CLEAN（无硬伤）**：三条判据全部过，或仅有不构成硬伤的轻微瑕疵
- **HARD_BUGS（硬伤清单）**：至少一条判据不过且你能指认冲突双方（记录说什么 vs 本章写什么）
- **UNDECIDABLE（无法判定）**：两份复核基准缺失/为空，或冲突无法在现有信息下确证——**拿不准就选这档，不要猜**

## 输出格式（严格遵守，只有这一种）
===REVIEW2=== CLEAN
===REVIEW2_ITEMS===
（无）
===END===

===REVIEW2=== HARD_BUGS
===REVIEW2_ITEMS===
- 硬伤：冲突双方各引一句（记录原文 vs 本章原文），可附章号
（每条硬伤一行，格式同上）
===END===

===REVIEW2=== UNDECIDABLE
===REVIEW2_ITEMS===
（一句话说明无法判定的原因）
===END===

你的输出**只上报、不写库**：程序只会把它转成待确认卡片交人工裁决，不会自动改任何记录。宁可 UNDECIDABLE，不可编造硬伤；宁可漏报轻微瑕疵，不可虚报冲突。只输出上述小节，不要解释、不要复述正文。"""


def parse_review2(text: str) -> dict:
    """review2 输出 → 三态解析（纯函数；stages 第二 pass 接线 TODO，B6 消费）。

    返回 {"verdict": "clean|hard_bugs|undecidable|", "items": [str, ...]}：
    - verdict 三态取小写；标记缺失/无法归一（畸形输出）→ ""（视为无效票，调用方
      按未产出处理）；空输入 → ("", [])；
    - items：===REVIEW2_ITEMS=== 段内的非空行（剥掉列表符号），最多 20 条防炸；
    - 容错：状态词同时认英文 token 与中文别名（无硬伤/硬伤/无法判定）；
      ===REVIEW2=== 与状态词被模型写到同一行或相邻行均可。
    """
    out = {"verdict": "", "items": []}
    text = text or ""
    if not text.strip():
        return out
    m = re.search(r"===\s*REVIEW2\s*===\s*(.*)", text)
    if m:
        head = m.group(1).strip()
        if not head:
            nxt = text[m.end():].lstrip().splitlines()
            head = nxt[0].strip() if nxt else ""
        token = head.split()[0].strip("：:，,。") if head else ""
        token = _REVIEW2_TOKENS.get(token.upper().strip("：:，,。"), "") or \
            _REVIEW2_TOKENS.get(token, "")
        out["verdict"] = token
    mi = re.search(r"===\s*REVIEW2_ITEMS\s*===(.*?)(?:===\s*END\s*===|$)", text, re.S)
    if mi:
        for line in mi.group(1).splitlines():
            line = line.strip().lstrip("-*•· ").strip()
            if line and line not in ("（无）", "(无)", "无"):
                out["items"].append(line)
            if len(out["items"]) >= 20:
                break
    return out


# 状态词归一表（英文 token 为主，中文别名为容错兜底）
_REVIEW2_TOKENS = {
    "CLEAN": "clean", "无硬伤": "clean",
    "HARD_BUGS": "hard_bugs", "HARDBUGS": "hard_bugs", "硬伤": "hard_bugs", "硬伤清单": "hard_bugs",
    "UNDECIDABLE": "undecidable", "无法判定": "undecidable",
}
