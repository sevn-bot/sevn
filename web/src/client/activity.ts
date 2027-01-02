export type FileEntry = {
  name: string;
  kind: "file" | "directory";
  size: number;
};
export type ToolAction = {
  seq: number;
  turn_id: string;
  agent_id: string;
  kind: string;
  name: string;
  output: string;
  exit_code?: number | null;
};
export type ContextUsage = {
  agent_id: string;
  turn_id: string;
  used_tokens: number | null;
  window_tokens: number | null;
  compactions: string[];
};
export type PanelMethods = {
  "files.list": { entries: FileEntry[] };
  "files.read": { text: string };
  "history.read": { actions: ToolAction[]; context: ContextUsage | null };
};
export type PanelParams = {
  "files.list": { bot_id: string; path: string };
  "files.read": { bot_id: string; path: string };
  "history.read": { bot_id: string; agent_id?: string; limit?: number };
};
