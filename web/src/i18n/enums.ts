/**
 * 全站中文枚举映射（frontend.md §11）。遇到未知代码时原样返回。
 */

export const RUN_STATUS_LABEL: Record<string, string> = {
  queued: "排队中",
  running: "运行中",
  awaiting_approval: "等待审批",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

export const RUN_OUTCOME_LABEL: Record<string, string> = {
  registered: "已入库登记",
  holdout_declined: "留出集审批未通过",
  holdout_failed: "留出集未达标",
  register_declined: "入库审批未通过",
  negative_budget: "预算耗尽（阴性结论）",
  negative_exhausted: "假设耗尽（阴性结论）",
  llm_unavailable: "模型暂不可用",
};

export const APPROVAL_KIND_LABEL: Record<string, string> = {
  holdout: "留出集审批",
  register: "因子入库审批",
  promote: "上线审批",
  retire: "下线审批",
  ops_action: "运维动作审批",
};

export const APPROVAL_STATUS_LABEL: Record<string, string> = {
  pending: "待处理",
  approved: "已批准",
  rejected: "已拒绝",
  expired: "已过期",
};

export const FACTOR_STATUS_LABEL: Record<string, string> = {
  draft: "草稿",
  candidate: "候选",
  approved: "已批准",
  production: "生产中",
  retired: "已下线",
  rejected: "已拒绝",
};

export const HARD_FAIL_LABEL: Record<string, string> = {
  lookahead_failed: "前视检测失败",
  max_corr_exceeded: "与已有因子相关性超限（>0.7）",
  low_coverage: "股票覆盖率低于 60%",
  not_significant: "多重检验未达显著性门槛（Holm p ≥ 0.05 且 BH q ≥ 0.10）",
  low_dsr: "Deflated Sharpe Ratio 未达标",
  sign_flip: "样本内前后半段 IC 符号反转",
  high_sector_share: "收益过度集中于单一行业",
};

export const BLOCK_REASON_LABEL: Record<string, string> = {
  already_decided: "该审批单已处于终态，无法重复决策",
  requires_approver: "当前角色为 researcher，需要 approver 及以上角色才能审批",
  requires_admin: "解除 Kill-switch 需要 admin 角色审批",
  self_approval_forbidden: "当前系统配置 approval.allow_self=false，禁止审批自己发起的请求",
  all_candidates_hard_fail: "所有候选均存在硬性否决项，只能选择拒绝",
};

export const EVIDENCE_DESC: Record<string, string> = {
  IS: "样本内（In-Sample）：仅用于探索与多重检验筛选",
  PSEUDO_OOS: "伪样本外（Pseudo-OOS）：留出集结果，可能受模型知识截止日污染",
  TRUE_OOS: "真样本外（True-OOS）：批准上线后的前向模拟盘表现",
};

export const ROLE_LABEL: Record<string, string> = {
  researcher: "研究员",
  approver: "审批人",
  admin: "管理员",
};

export function labelOf(map: Record<string, string>, code: string | null | undefined): string {
  if (!code) return "—";
  return map[code] ?? code;
}
