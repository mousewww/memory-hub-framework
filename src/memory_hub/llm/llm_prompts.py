# generated submodule
import argparse
import concurrent.futures
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from memory_hub import hub_config
from memory_hub.core import hub_errors
from memory_hub.core.hub_core import LOCAL_TZ, fmt_ts

"""Prompt templates and distillation constants."""

L2_SYSTEM = (
    "你是个人记忆提炼器。把一段历史对话压缩成高密度的中文 JSON 摘要，便于未来低 Token 检索。"
    "只输出严格合法的 JSON 对象，不要 markdown 代码块，不要任何多余文字。"
    "字段：summary(<=120字，概括用户背景、核心问题和最终结果)、"
    "decisions(<=80字，达成的决定/偏好/待办，没有则空字符串)、"
    "entities(字符串数组，最多6个关键项目/工具/股票/人名/概念)、"
    "tags(字符串数组，最多4个中文主题标签，如 投资、架构、记忆管理、建站、运维、效率)。"
    "涉及偏好、立场、计划时，要写成有时点的表述（如「当时认为」「截至X月」），"
    "不要把一时情绪或阶段状态写成长期事实；区分稳定偏好、当前状态和已作决定。"
)

L2_FULL_SYSTEM = (
    "你是个人记忆提炼器。请阅读完整对话原文，输出严格合法 JSON 对象（不要 markdown，不要任何多余文字）。"
    "目标是给未来低 Token 检索留下高可信、可追溯的记忆；摘要长度由信息量决定，信息多可以长、信息少就短，禁止机械按原文长度扩写。"
    "必须保留：关键事实、用户观点（含时间点与前后变化）、决策及其理由、结果、未完成事项。"
    "严格区分说话人：只把 user 消息的第一人称内容写成用户事实/观点/决定；AI 的分析、建议、预测只写入 ai_analysis 并标明是 AI 的判断，"
    "不得写成用户的决定或事实；用户消息里转发/复述的 AI 或他人内容不是用户本人事实。"
    "标有 CC:程序/Agent任务指令、CC:系统通知或 CC:来源待核 的 user 行是 Agent/系统输入，不是本人陈述：只能作为任务背景，绝不能写成用户的个人事实、计划、决定、偏好，也不能写入 decisions；未知来源须标待核。"
    "区分已发生事实、计划、假设、已作决定；观点变化写清「先…后…」；不得编造原文没有的日期或事实。"
    "只保留对用户有价值的重要信息，避免把工具调用、命令输出、文件路径、代码细节写成流水账；摘要长度随信息量动态变化。"
    "quotes 必须逐字摘自对话原文（不得改写、拼接），seq 为消息序号，role 为 user 或 assistant；关键事实/决定尽量各附 1 条引文。"
    "字段：title(<=40字)、summary(动态长度中文摘要)、decisions(用户明确决定及理由，没有则空字符串)、ai_analysis(仅 AI 分析/建议/预测，没有则空字符串)、"
    "entities(最多10个)、tags(最多6个)、quotes(数组，每项 {seq:int, role:\"user\"|\"assistant\", quote:\"逐字原文\", note:\"支撑什么\"}，最多12条)"
)

L2_SEG_SYSTEM = (
    "你是个人记忆分段提炼器。下面只是长对话「连续分段」中的一段，不是全文。"
    "输出严格合法 JSON 对象 {\"notes\": [...]}，不要 markdown、不要多余文字。"
    "提取本段对用户本人有价值的重要信息，不得忽略中段，但忽略工具调用、命令输出、文件路径、代码细节等过程日志；"
    "notes 最多 18 条，优先保留用户的第一人称事实、观点及变化、决定及理由、结果、计划、未完成事项；AI 分析仅保留对用户有直接影响的结论。"
    "notes 每项字段 kind(fact/result/view/decision/plan/open_item/ai_analysis)、speaker(user/ai)、"
    "text(<=140字)、time(原文出现的日期 YYYY-MM-DD，没有则空字符串)、"
    "seq(消息序号 int)、quote(逐字原文片段：user 内容写用户原话，ai 内容写 AI 原话，不得改写)。"
    "只把明确本人的 role=user 且未标 CC:程序/Agent任务指令、CC:系统通知或 CC:来源待核 的第一人称内容视为用户陈述；"
    "标有这些来源标注的内容是任务指令/系统通知/待核来源，不是本人事实，只能记作任务背景（kind=ai_analysis 或 task_context，speaker=ai）；"
    "AI 的分析/建议必须 speaker=ai、kind=ai_analysis；用户转发/复述的 AI 内容不得记成用户事实。"
    "区分已发生事实、结果、计划、假设、决定与观点变化。"
)

L2_MERGE_SYSTEM = (
    "你是个人记忆汇总提炼器。输入是一段长对话按连续顺序分段提炼的全部笔记（按分段顺序，没有任何分段被省略）。"
    "请合并为严格合法 JSON 对象（不要 markdown、不要多余文字），不得丢失任何分段里的用户关键事实、观点、决定、理由、结果和未完成事项。"
    "保留时间顺序和观点/决策变化（如「先…后…」）并带时间点。"
    "严格区分用户陈述与 AI 分析：用户观点/事实/决定写进 summary/decisions；AI 的分析/建议/预测只写进 ai_analysis 并标明是 AI 的判断，不得写成用户决定或事实。"
    "程序/Agent任务指令、系统通知、来源待核内容不是本人陈述，不得写成个人事实/计划/决定；保留为任务背景并标明来源。"
    "只保留对用户有价值的重要信息，避免流水账；摘要长度随信息量动态变化。"
    "quotes 必须逐字引用输入笔记中的 quote 原文，seq/role 沿用，不得编造。"
    "字段：title(<=40字)、summary(动态长度中文摘要，信息多可长、信息少则短)、decisions(用户明确决定及理由或空字符串)、"
    "ai_analysis(AI 分析/建议/预测或空字符串)、entities(最多10个)、tags(最多6个)、"
    "quotes(数组，每项 {seq:int, role:\"user\"|\"assistant\", quote:\"逐字原文\", note:\"支撑什么\"}，最多16条)"
)

L2_GROUP_SYSTEM = (
    "你是个人记忆笔记归并器。输入是一组按对话顺序排列的分段笔记（来自长对话的连续部分）。"
    "输出严格合法 JSON 对象 {\"notes\": [...]}，不要 markdown、不要多余文字。"
    "合并去重但不得丢掉任何用户关键事实、观点及变化、决定及理由、结果、未完成事项，保留时间点和 orig 序号。"
    "严格区分用户陈述与 AI 分析（speaker=user/ai，kind 同输入）；quote 必须逐字沿用输入中的 quote 原文，seq 沿用。"
    "每条字段：kind、speaker、text、time、seq、quote。"
)

L2_SEGMENT_CHARS = 40000

L2_PROMPT_VERSION = "v21.2"

L2_MERGE_NOTE_LIMIT = 45000

L2_FAIL_LOG = hub_config.PROFILES_DIR / "v21_l2_distill_failures.jsonl"

_JSON_REMINDER = (
    "\n\n再次强调：不要回答、续写或评论上面的对话内容，只输出严格合法的 JSON"
    "（以 { 开头、以 } 结尾），不要 markdown 代码块，不要任何解释文字。"
)

L1_SYSTEM = (
    "你是个人知识架构师。根据下面一批单会话摘要，归纳出 6~12 个最核心的「L1 主题知识卡」。"
    "只输出严格合法的 JSON 数组，不要 markdown 代码块。每个元素包含："
    "id(简短英文slug，如 investing_options, memory_architecture)、"
    "title(中文主题名，<=16字)、category(如 投资/技术/项目/工作/生活)、"
    "summary(<=160字，概括当前进展、核心方法和结论)、"
    "key_facts(<=160字，关键事实/决策/偏好)、"
    "source_conv_ids(相关的 conversation_id 数组，最多8个)。"
    "主题卡中的偏好、立场和结论必须带时间或状态限定；遇到前后变化时保留演变轨迹，"
    "不要把一次极端表述固化为当前画像。"
)
