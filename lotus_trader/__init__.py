# -*- coding: utf-8 -*-
"""lotus_trader —— 炒股 Agent 分层内核。

层次（自下而上）：
  feed     数据层：行情 / 技术面 / 新闻 / 公告 / 快讯
  brain    大脑层：LLM 把上下文压成结构化信号
  planner  决策层：信号 → 具体委托计划 + 风控硬规则
  executor 执行层：把计划交给交易客户端（默认 dry-run）
  core     基础设施：配置 / LLM 通道 / 审计日志

铁律：大脑永远不直接下单；任何委托必须过 planner 的风控校验。
"""
__version__ = "0.1.0"
