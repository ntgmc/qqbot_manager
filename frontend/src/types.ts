export type Role = "member" | "admin" | "group_owner" | "super_admin" | "owner";
export type View =
  | "overview"
  | "groups"
  | "grouping"
  | "qa"
  | "plugins"
  | "commands"
  | "settings"
  | "requests"
  | "permissions"
  | "codex";
export type Module =
  | "manager_suite"
  | "arknights_reminders"
  | "operator_guess"
  | "prts_difficulty"
  | "call_admin";
export type Preview = {
  role: "admin" | "group_owner" | "super_admin";
  groupId?: number;
} | null;
export interface Capabilities {
  group_management: boolean;
  codex_notify: boolean;
  configure_groups: boolean;
  configure_plugins: boolean;
  runtime_config: boolean;
  request_manager: boolean;
  management_qa: boolean;
  qa_permission: boolean;
  plugin_overview: boolean;
  permission_preview: boolean;
}
export interface Group {
  id: number;
  name: string;
  alias: string;
  member_count: number;
  max_member_count: number;
  joined: boolean;
  managed: boolean;
  management_group: boolean;
  management_group_id: number;
  actor_role: Role;
  plugins: Record<string, boolean>;
}
export interface ManagementGroupsData {
  default_group_id: number;
  group_assignments: Record<number, number>;
  super_admins: { user_id: number; management_group_ids: number[] }[];
}
export interface CapacityReport {
  management_group_id: number;
  name: string;
  queried_at: number;
  group_count: number;
  total_members: number;
  total_free_slots: number;
  distribution: { start: number; end: number; count: number }[];
  recommendations: {
    group_id: number;
    name: string;
    alias: string;
    member_count: number;
    max_member_count: number;
    free_slots: number;
  }[];
  unavailable_group_ids: number[];
  unjoined_group_ids: number[];
}
export interface Plugin {
  name: string;
  label: string;
  version: string;
  loaded: boolean;
  configurable: boolean;
  cache_clearable: boolean;
  description: string;
  enabled_group_ids: number[];
  enabled_group_count: number;
}
export interface State {
  bot_online: boolean;
  message_sending_enabled: boolean;
  bot_id: number;
  actor_id: number;
  actor_role: Role;
  capabilities: Capabilities;
  groups: Group[];
  maa_auto_upload_group_ids: number[];
  plugins: Plugin[];
  management_groups: {
    id: number;
    name: string;
    primary: boolean;
    assigned_count: number;
  }[];
  runtime_config: string;
  permission_preview_role: string | null;
  permission_preview_group_id: number | null;
}
export interface Command {
  word?: string;
  scope?: string;
  minimum_role?: Role;
  usage: string;
  description: string;
  confirmation?: boolean;
  direct_management_entry?: boolean;
}
export interface GroupSnapshot {
  group_id: number;
  settings: {
    welcome_text?: string | null;
    welcome_enabled?: boolean | number | null;
    auto_cleanup_enabled?: boolean | number;
    cleanup_inactive_days?: number | null;
    cleanup_max_level?: number | null;
  } | null;
  verification: { mode: string; timeout_seconds: number } | null;
  qa_count: number;
  active_violation_count: number;
  whitelist: unknown[];
  verification_questions: unknown[];
}
export interface ControlState {
  commands: Partial<Record<Module, Command[]>>;
  manager: { groups: GroupSnapshot[]; [key: string]: unknown };
  plugins: Record<string, unknown>;
}
export interface ControlResult {
  ok: boolean;
  result: unknown;
  confirmation_required: boolean;
  confirmation_target: Module | null;
}
export type AnswerBlock =
  { type: "text"; text: string } | { type: "image"; filename: string };
export interface QaEntry {
  id: number;
  match_mode: "exact" | "fuzzy" | "regex";
  question: string;
  answer_text: string;
  answer_content: AnswerBlock[];
  image_count: number;
  updated_at: number;
}
export interface QaData {
  entries: QaEntry[];
  setting: { access_mode: string; restricted_message: string } | null;
  limits: { max_images: number; max_image_bytes: number };
}
export type Notify = (
  message: string,
  kind?: "success" | "error" | "info",
) => void;
export type Confirm = (message: string) => Promise<boolean>;
export type Execute = (
  target: Module,
  command: string,
  groupId?: number | null,
  confirmMessage?: string,
) => Promise<ControlResult | null>;
export interface PageProps {
  state: State;
  preview: Preview;
  notify: Notify;
  confirm: Confirm;
  refresh: () => Promise<void>;
}
