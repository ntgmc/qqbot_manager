import type {
  Command,
  Group,
  Module,
  Role,
  View,
  Capabilities,
} from "./types.ts";

export const roleLabels: Record<Role, string> = {
  member: "成员",
  admin: "普通管理",
  group_owner: "群主",
  super_admin: "超管",
  owner: "所有者",
};
export const moduleLabels: Record<Module, string> = {
  manager_suite: "管理套件",
  arknights_reminders: "截止提醒",
  operator_guess: "猜干员",
  prts_difficulty: "PRTS 难度",
  call_admin: "管理召唤",
};
export const viewLabels: Record<View, string> = {
  overview: "概览",
  groups: "群聊管理",
  grouping: "分组管理",
  qa: "问答管理",
  plugins: "插件应用",
  commands: "高级命令",
  settings: "运行时配置",
  requests: "请求管理",
  permissions: "权限预览",
  codex: "Codex 通知",
};
const ranks: Record<Role, number> = {
  member: 0,
  admin: 1,
  group_owner: 2,
  super_admin: 3,
  owner: 4,
};
export const roleAllows = (role: Role, minimum: Role) =>
  ranks[role] >= ranks[minimum];
export const managedGroups = (groups: Group[]) =>
  groups.filter((g) => g.joined && g.managed && !g.management_group);
export const groupLabel = (g: Group) =>
  `${g.name || g.alias || "未命名群"} · ${g.id}`;
export const resultText = (value: unknown) =>
  typeof value === "string" ? value : JSON.stringify(value, null, 2);
export function viewAllowed(view: View, c: Capabilities): boolean {
  if (view === "codex") return !!c.codex_notify;
  if (view === "requests") return !!c.request_manager;
  if (view === "grouping") return !!c.configure_groups;
  if (["overview", "groups", "qa", "commands"].includes(view))
    return c.group_management;
  return view === "plugins"
    ? c.plugin_overview
    : view === "settings"
      ? c.runtime_config
      : view === "permissions"
        ? c.permission_preview
        : true;
}
export function needsGroup(target: Module, item?: Command): boolean {
  return (
    target === "operator_guess" ||
    (target === "manager_suite" &&
      item?.scope === "group" &&
      !item.direct_management_entry)
  );
}
export function buildCommand(
  target: Module,
  item: Command | undefined,
  text: string,
  groupId: string,
): string {
  const command = text.trim();
  if (!command) throw new Error("填写命令后重试。");
  if (needsGroup(target, item) && !groupId)
    throw new Error("选择目标群后重试。");
  if (
    target === "manager_suite" &&
    needsGroup(target, item) &&
    !command.startsWith(`${groupId} `)
  ) {
    return `${groupId} ${command}`;
  }
  return command;
}
const mutatingWords = new Set([
  "撤回",
  "禁言",
  "踢",
  "拉黑",
  "设管",
  "撤管",
  "警告",
  "撤警",
  "违禁词",
  "白名单",
  "锁群",
  "解锁群",
  "自动清理",
  "入群验证",
  "头衔申请",
  "欢迎",
  "风控强度",
  "问答",
  "解黑",
  "全局问答",
  "全局违禁词",
  "全局同步",
  "全局解锁",
  "全局欢迎",
  "群别名",
  "管理分组",
  "配置",
  "更新插件",
  "重启插件",
]);
export function needsConfirmation(
  target: Module,
  item: Command | undefined,
  command: string,
): boolean {
  if (item?.confirmation) return false;
  if (target === "manager_suite") return mutatingWords.has(item?.word || "");
  if (target === "arknights_reminders")
    return !/^(提醒管理 )?(状态|候选)(?: |$)/.test(command);
  if (target === "operator_guess")
    return !/^(状态|排行|别名 查看)(?: |$)/.test(command);
  return command !== "状态";
}
export function memberCommand(
  action: string,
  input: string,
  minutes: string,
  reason: string,
): string {
  const targets = input.trim();
  if (!/^[1-9]\d*(?:,[1-9]\d*)*$/.test(targets))
    throw new Error("输入有效 QQ 号；多个目标使用英文逗号分隔。");
  const ids = targets.split(",").map((id) => BigInt(id).toString());
  if (new Set(ids).size !== ids.length) throw new Error("目标成员不能重复。");
  if (
    action === "mute" &&
    (!/^\d+$/.test(minutes) || Number(minutes) < 1 || Number(minutes) > 43200)
  ) {
    throw new Error("禁言时间必须是 1 至 43200 分钟的整数。");
  }
  return action === "mute"
    ? `禁言 ${targets} ${minutes}`
    : action === "unmute"
      ? `禁言 ${targets} 0`
      : action === "warn"
        ? `警告 ${targets}${reason.trim() ? ` ${reason.trim()}` : ""}`
        : `踢 ${targets}`;
}
