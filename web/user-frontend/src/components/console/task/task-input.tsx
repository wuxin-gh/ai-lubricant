import { ConstsCliName, ConstsTaskType, type DomainSkillListItem } from "@/api/Api";
import { useCommonData } from "@/components/console/data-provider";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuPortal, DropdownMenuSub, DropdownMenuSubContent, DropdownMenuSubTrigger, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { Field, FieldContent, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { InputGroup, InputGroupTextarea } from "@/components/ui/input-group";
import { InputGroupAddon } from "@/components/ui/input-group";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import { findIdentitiesForRepoUrl, getGitPlatformIcon, selectNode, selectPreferredTaskModel, uploadFileWithPresignedUrl } from "@/utils/common";
import { NODE_ROLE_LABEL, isNodeUsable } from "@/api/nodes";
import { apiRequest } from "@/utils/requestUtils";
import { IconSend, IconSourceCode, IconUpload, IconMessage, IconRobot, IconFolder } from "@tabler/icons-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { flushSync } from "react-dom";
import { toast } from "sonner";
import { VoiceInputButton } from "./voice-input-button";
import { TaskConcurrentLimitDialog } from "./task-concurrent-limit-dialog";
import { defaultSkills } from "@/utils/config";
import { IS_OFFLINE_EDITION } from "@/utils/edition";
import { readStoredTaskDialogParams, writeStoredTaskDialogParams } from "./task-dialog-params-storage";
import { ALL_SKILLS_TAG, TaskSkillSelector } from "./task-skill-selector";
import { MAX_TASK_CONTENT_LENGTH } from "./task-content-limit";
import { filterSelectableSkillIds } from "./task-skill-selection";
import { EditorResourcePicker } from "@/components/console/editor/resource-picker";
import StartDevelopTaskDialog from "@/components/console/project/start-develop-task-dialog";
import {
  createConversation,
  listAgents,
  listAvailableMcp,
  listUsableKeys,
  listChatModels,
  sendMessageStream,
  createChatConversation,
  chatSendStream,
  type AgentInstance,
  type AvailableMcpItem,
  type RuntimeKeyItem,
  type AvailableModel,
} from "@/api/agentClient";
import { useTranslation } from "react-i18next";

type DomainSkill = DomainSkillListItem & { tags?: string[] };

/**
 * 新任务模式：
 * - chat：普通对话任务，露出对话模型选择（默认）。
 * - agent：选择一个具体 Agent（子菜单），跳到 Agent 对话页新建会话。
 * - project：选择一个具体项目（子菜单），露出 MCP / 技能选择。
 *
 * agent / project 必须从子菜单里选中具体条目才生效，只点父项不切换。
 */
type TaskMode = "chat" | "agent" | "project";

interface TaskInputProps {
  onTaskCreated: () => void;
}

export function TaskInput({ onTaskCreated }: TaskInputProps) {
  const navigate = useNavigate()
  const { t } = useTranslation()
  const [taskContent, setTaskContent] = useState<string>("");
  const taskType = ConstsTaskType.TaskTypeDevelop;
  const [skillPopoverOpen, setSkillPopoverOpen] = useState<boolean>(false);
  const [selectedRepo, setSelectedRepo] = useState<string>("");
  const [selectedRepoDisplayName, setSelectedRepoDisplayName] = useState<string>("");
  const [selectedRepoFromMyRepos, setSelectedRepoFromMyRepos] = useState<boolean>(false);
  const [selectedSkill, setSelectedSkill] = useState<string[]>(defaultSkills);
  const [skillList, setSkillList] = useState<DomainSkill[]>([]);
  const [activeSkillTag, setActiveSkillTag] = useState<string>(ALL_SKILLS_TAG);

  const [selectedModelId, setSelectedModelId] = useState<string>("");
  const [selectedNodeId, setSelectedNodeId] = useState<string>("");
  const [selectedIdentityId, setSelectedIdentityId] = useState<string>("");
  const [branch, setBranch] = useState<string>("");

  const [dialogOpen, setDialogOpen] = useState<boolean>(false);
  const [creatingTask, setCreatingTask] = useState<boolean>(false);
  const [limitDialogOpen, setLimitDialogOpen] = useState(false);

  const [uploadDialogOpen, setUploadDialogOpen] = useState<boolean>(false);
  const [uploadingZip, setUploadingZip] = useState<boolean>(false);
  const [selectedZipFile, setSelectedZipFile] = useState<File | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  // ── 模式：对话（默认） / Agent 对话 / 项目 ────────────────────────────
  const [mode, setMode] = useState<TaskMode>("chat");
  const [modeMenuOpen, setModeMenuOpen] = useState(false);
  const [agents, setAgents] = useState<AgentInstance[]>([]);
  const [selectedAgentId, setSelectedAgentId] = useState<number | null>(null);
  const [selectedProjectId, setSelectedProjectId] = useState<string>("");
  const [availableMcp, setAvailableMcp] = useState<AvailableMcpItem[]>([]);
  const [selectedMcp, setSelectedMcp] = useState<Record<string, unknown>[]>([]);
  const [runtimeKeys, setRuntimeKeys] = useState<RuntimeKeyItem[]>([]);
  const [selectedApiKeyId, setSelectedApiKeyId] = useState<number | null>(null);
  const [chatModels, setChatModels] = useState<AvailableModel[]>([]);
  const [modelSearch, setModelSearch] = useState("");
  const [agentExecution, setAgentExecution] = useState<{ content: string; status: "running" | "done" | "error"; error?: string } | null>(null);
  const agentAbortRef = useRef<(() => void) | null>(null);

  const { models, nodes, identities, subscription, projects } = useCommonData();

  // Agent 列表按需拉一次：模式菜单的 Agent 子菜单要列出可用 Agent。
  useEffect(() => {
    let active = true;
    listAgents()
      .then((list) => { if (active) setAgents(list.filter((a) => a.enabled)); })
      .catch(() => { if (active) setAgents([]); });
    return () => { active = false; };
  }, []);

  // 项目模式才需要 MCP 目录；进入该模式时懒加载一次。
  useEffect(() => {
    if (mode !== "project" || availableMcp.length > 0) return;
    let active = true;
    listAvailableMcp()
      .then((resp) => {
        if (active) setAvailableMcp([...resp.builtin, ...resp.admin, ...resp.upstream]);
      })
      .catch(() => { if (active) setAvailableMcp([]); });
    return () => { active = false; };
  }, [mode, availableMcp.length]);

  // 对话/项目模式需要 API Key；懒加载可用网关 Key（自有 + 分组授权系统 key）。
  useEffect(() => {
    if (mode === "agent" || runtimeKeys.length > 0) return;
    let active = true;
    listUsableKeys()
      .then((keys) => {
        if (!active) return;
        const enabled = keys.filter((k) => !k.disabled);
        setRuntimeKeys(enabled);
        if (enabled.length > 0) setSelectedApiKeyId((current) => current ?? enabled[0].id);
      })
      .catch(() => { if (active) setRuntimeKeys([]); });
    return () => { active = false; };
  }, [mode, runtimeKeys.length]);

  // API Key 变化 -> 重拉该 Key 白名单下可用模型，并校正当前选中模型（不在新列表则清空）。
  useEffect(() => {
    if (mode === "agent" || selectedApiKeyId == null) {
      setChatModels([]);
      return;
    }
    let active = true;
    listChatModels(selectedApiKeyId)
      .then((list) => {
        if (!active) return;
        setChatModels(list);
        setSelectedModelId((current) => (current && list.some((m) => m.id === current) ? current : list[0]?.id || ""));
      })
      .catch(() => { if (active) setChatModels([]); });
    return () => { active = false; };
  }, [mode, selectedApiKeyId]);

  const selectedAgent = useMemo(
    () => agents.find((a) => a.id === selectedAgentId) || null,
    [agents, selectedAgentId]
  );
  const selectedProject = useMemo(
    () => projects.find((p) => p.id === selectedProjectId) || null,
    [projects, selectedProjectId]
  );

  const filteredChatModels = useMemo(() => {
    const keyword = modelSearch.trim().toLocaleLowerCase()
    if (!keyword) return chatModels
    return chatModels.filter((model) => [model.name, model.remark, model.id, model.description]
      .filter(Boolean)
      .some((value) => String(value).toLocaleLowerCase().includes(keyword)))
  }, [chatModels, modelSearch])

  const selectedChatModel = useMemo(
    () => chatModels.find((model) => model.id === selectedModelId) || null,
    [chatModels, selectedModelId]
  );

  const modeLabel = useMemo(() => {
    if (mode === "agent") {
      return selectedAgent
        ? `Agent · ${selectedAgent.display_name || selectedAgent.name}`
        : "Agent 对话";
    }
    if (mode === "project") {
      return selectedProject ? `项目 · ${selectedProject.name}` : "项目";
    }
    return "对话";
  }, [mode, selectedAgent, selectedProject]);

  const ModeIcon = mode === "agent" ? IconRobot : mode === "project" ? IconFolder : IconMessage;

  /** 选中一个具体 Agent：切到 agent 模式并跳到 Agent 对话页新建会话。 */
  const handlePickAgent = (agent: AgentInstance) => {
    setMode("agent");
    setSelectedAgentId(agent.id);
    setModeMenuOpen(false);
  };

  /** 选中一个具体项目：切到 project 模式，露出 MCP / 技能选择。 */
  const handlePickProject = (projectId: string) => {
    const project = projects.find((item) => item.id === projectId);
    setMode("project");
    setSelectedProjectId(projectId);
    setSelectedRepo(project?.repo_url || "");
    setSelectedRepoDisplayName("");
    setSelectedIdentityId(project?.git_identity_id || "none");
    setSelectedRepoFromMyRepos(true);
    setModeMenuOpen(false);
  };

  const executeAgentInPlace = async () => {
    if (!selectedAgentId) {
      toast.error("请从模式菜单的 Agent 子菜单选择一个 Agent");
      return;
    }
    setCreatingTask(true);
    setAgentExecution({ content: "", status: "running" });
    try {
      const conversation = await createConversation({
        agent_id: selectedAgentId,
        // Agent 模式不传模型：Agent 用自己配置里绑定的网关 Key/模型，前端不覆盖。
      });
      const { response, abort } = sendMessageStream(conversation.id, taskContent.trim());
      agentAbortRef.current = abort;
      await streamAgentResponse(await response);
    } catch (error) {
      setAgentExecution({ content: "", status: "error", error: error instanceof Error ? error.message : "Agent 执行失败" });
    } finally {
      agentAbortRef.current = null;
      setCreatingTask(false);
    }
  };

  // 流式读取 Agent SSE 响应，把 content 事件累加进 agentExecution。
  const streamAgentResponse = async (response: Response) => {
    if (!response.ok || !response.body) throw new Error(`HTTP ${response.status}`);
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let content = "";
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split("\n");
      buffer = lines.pop() || "";
      for (const line of lines) {
        const data = line.trim().startsWith("data:") ? line.trim().slice(5).trim() : "";
        if (!data || data === "[DONE]") continue;
        try {
          const event = JSON.parse(data) as { type?: string; text?: string; message?: string };
          if (event.type === "content") {
            content += event.text || "";
            setAgentExecution({ content, status: "running" });
          }
          if (event.type === "error") throw new Error(event.message || "执行失败");
        } catch (error) {
          if (error instanceof Error && error.message !== "Unexpected end of JSON input") throw error;
        }
      }
    }
    setAgentExecution({ content, status: "done" });
  };

  // 对话/项目模式：用 API Key + 模型发起一次 chat 会话并流式显示（与聊天页同口径）。
  const executeChatInPlace = async () => {
    if (!selectedApiKeyId) {
      toast.error("请选择 API Key");
      return;
    }
    if (!selectedModelId) {
      toast.error("请选择模型");
      return;
    }
    setCreatingTask(true);
    setAgentExecution({ content: "", status: "running" });
    try {
      const conversation = await createChatConversation({
        title: taskContent.slice(0, 30) || "新对话",
        model: selectedModelId,
      });
      const { response, abort } = chatSendStream({
        api_key_id: selectedApiKeyId,
        model: selectedModelId,
        messages: [{ role: "user", content: taskContent.trim() }],
      });
      agentAbortRef.current = abort;
      const result = await response;
      if (!result.ok || !result.body) throw new Error(`HTTP ${result.status}`);
      const reader = result.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let content = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop() || "";
        for (const line of lines) {
          const data = line.trim().startsWith("data:") ? line.trim().slice(5).trim() : "";
          if (!data || data === "[DONE]") continue;
          try {
            const chunk = JSON.parse(data) as { choices?: Array<{ delta?: { content?: string } }>; error?: { message?: string } };
            if (chunk.error) throw new Error(chunk.error.message || "上游错误");
            const delta = chunk.choices?.[0]?.delta?.content;
            if (delta) {
              content += delta;
              setAgentExecution({ content, status: "running" });
            }
          } catch (error) {
            if (error instanceof Error && error.message !== "Unexpected end of JSON input") throw error;
          }
        }
      }
      setAgentExecution({ content, status: "done" });
      void conversation;
    } catch (error) {
      setAgentExecution({ content: "", status: "error", error: error instanceof Error ? error.message : "对话执行失败" });
    } finally {
      agentAbortRef.current = null;
      setCreatingTask(false);
    }
  };

  useEffect(() => {
    const userChoiceStillValid =
      selectedIdentityId === "none" ||
      identities.some((id) => id.id === selectedIdentityId);
    if (userChoiceStillValid) {
      return;
    }
    const matched = findIdentitiesForRepoUrl(selectedRepo, identities);
    setSelectedIdentityId(matched[0]?.id || "none");
  }, [selectedRepo, identities, selectedIdentityId])

  const fetchSkillList = useCallback(() => {
    apiRequest('v1SkillsList', {}, [], (resp) => {
      if (resp.code === 0) {
        const skills = resp.data || [];
        setSkillList(skills);
        setSelectedSkill((prev) => filterSelectableSkillIds(prev, skills));
      } else {
        toast.error(resp.message || t("taskWorkflow.toast.fetchSkillsFailed"));
      }
    });
  }, [t]);

  useEffect(() => {
    fetchSkillList();
  }, [fetchSkillList]);

  const setDefaultConfig = () => {
    const storedParams = readStoredTaskDialogParams();
    // 项目模式顶部已经按 API Key 选好了模型，参数弹框不要再用全局任务模型覆盖它。
    if (!selectedModelId) {
      setSelectedModelId(selectPreferredTaskModel(models, subscription));
    }
    // Runtime is a chosen agent-compose node. Prefer the last-used node when it
    // is still usable, else the first usable node.
    const storedNodeUsable = storedParams.nodeId
      && nodes.some((node) => node.node_id === storedParams.nodeId && isNodeUsable(node));
    setSelectedNodeId(storedNodeUsable ? (storedParams.nodeId as string) : selectNode(nodes, true));
  };

  const selectedModel = useMemo(
    () => models.find((model) => model.id === selectedModelId),
    [models, selectedModelId]
  );
  const selectedModelLabel = selectedChatModel?.name
    || selectedChatModel?.remark
    || selectedChatModel?.id
    || selectedModel?.model
    || t("taskWorkflow.model.select");

  const inputPlaceholder = useMemo(() => {
    if (mode === "agent" && selectedAgent) {
      return `向 ${selectedAgent.display_name || selectedAgent.name} 提问…`
    }
    if (mode === "project" && selectedProject) {
      return `在项目「${selectedProject.name}」中开始开发…`
    }
    return t("taskWorkflow.input.placeholder")
  }, [mode, selectedAgent, selectedProject, t])

  const taskContentLength = taskContent.length;
  const taskContentTooLong = taskContentLength > MAX_TASK_CONTENT_LENGTH;

  const validateTaskContent = () => {
    if (!taskContent.trim()) {
      toast.error(t("taskWorkflow.toast.missingContent"));
      return false;
    }

    if (taskContentTooLong) {
      toast.error(t("taskWorkflow.input.contentTooLong", { maxCount: MAX_TASK_CONTENT_LENGTH }));
      return false;
    }

    return true;
  };

  const readyToExecuteTask = () => {
    if (!validateTaskContent()) {
      return;
    }

    if (!selectedModelId) {
      toast.error(t("taskWorkflow.toast.missingModel"));
      return;
    }

    if (!selectedNodeId) {
      toast.error(t("taskWorkflow.toast.missingNode", "请选择运行节点"));
      return;
    }

    writeStoredTaskDialogParams({ nodeId: selectedNodeId });

    executeTask();
  };

  const executeTask = async () => {
    if (!validateTaskContent()) {
      return;
    }

    setCreatingTask(true);
    await apiRequest('v1UsersTasksCreate', {
      cli_name: ConstsCliName.CliNameOpencode,
      content: taskContent,
      git_identity_id: (selectedIdentityId && selectedIdentityId !== "none") ? selectedIdentityId : undefined,
      node_id: selectedNodeId,
      model_id: selectedModelId,
      task_type: taskType,
      repo: selectedRepoDisplayName.endsWith('.zip') ? {
        zip_url: selectedRepo,
        repo_filename: selectedRepoDisplayName,
      } : {
        repo_url: selectedRepo || undefined,
        branch: branch || undefined,
      },
      extra: {
        skill_ids: selectedSkill,
        // 项目模式把选中的项目 id 带进 extra（后端 TaskExtraConfig 支持的字段）。
        // MCP/API Key 是前端交互态，不塞进任务协议——沿用现有 model_id 作为模型来源。
        ...(mode === "project" && selectedProjectId ? { project_id: selectedProjectId } : {}),
      },
      resource: {
        core: 2,
        memory: 8 * 1024 * 1024 * 1024,
        life: 3 * 60 * 60,
      },
    }, [], (resp) => {
      if (resp.code === 0) {
        toast.success(t("taskWorkflow.toast.taskStarted"));
        onTaskCreated();
        navigate(`/console/task/${resp.data?.id}`);
      } else if (resp.code === 10811) {
        setLimitDialogOpen(true);
      } else {
        toast.error(resp.message || t("taskWorkflow.toast.taskStartFailed"));
      }
    });
    setDialogOpen(false);
    setCreatingTask(false);
  };

  const handleZipFileSelect = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    
    e.target.value = "";
    
    if (!file.name.endsWith('.zip')) {
      toast.error(t("taskWorkflow.toast.invalidZipFile"));
      return;
    }

    const maxSize = 10 * 1024 * 1024;
    if (file.size > maxSize) {
      toast.error(t("taskWorkflow.toast.zipTooLarge"));
      return;
    }
    
    setSelectedZipFile(file);
    setUploadDialogOpen(true);
  };

  const handleZipUpload = async () => {
    if (!selectedZipFile) {
      toast.error(t("taskWorkflow.toast.missingUploadFile"));
      return;
    }

    setUploadingZip(true);
    try {
      const uploadedFile = await uploadFileWithPresignedUrl(selectedZipFile);

      setSelectedRepo(uploadedFile.accessUrl);
      setSelectedRepoDisplayName(selectedZipFile.name);
      setSelectedRepoFromMyRepos(false);
      setUploadDialogOpen(false);
      setSelectedZipFile(null);
      toast.success(t("taskWorkflow.toast.zipUploaded"));
    } catch (error) {
      toast.error(t("taskWorkflow.toast.uploadFailed", { message: (error as Error).message }));
    } finally {
      setUploadingZip(false);
    }
  };

  const handleExecuteButtonClick = () => {
    if (!validateTaskContent()) {
      return;
    }

    // Agent 模式：用 Agent 自身配置的网关 Key/模型，在当前页直接发起 Agent 会话。
    if (mode === "agent") {
      if (!selectedAgentId) {
        toast.error("请从模式菜单的 Agent 子菜单选择一个 Agent");
        return;
      }
      void executeAgentInPlace();
      return;
    }

    // 对话模式 = 快捷模式：用所选 API Key + 模型直接发起一次 chat 会话，不落开发任务。
    if (mode === "chat") {
      void executeChatInPlace();
      return;
    }

    // 项目模式 = 真正的开发任务：仍走 v1UsersTasksCreate（占执行节点、克隆仓库、
    // 跑 opencode）。API Key + 模型只作为该任务的模型来源。
    if (!selectedProjectId || !selectedProject) {
      toast.error("请从模式菜单的项目子菜单选择一个项目");
      return;
    }
    // 项目模式复用项目现有的开发会话弹框；它支持编辑器、父 Key 和模型多选，
    // 而不是走只接受单个 model_id 的旧任务创建入口。
    setDialogOpen(true);
  };

  const skillTags = useMemo(() => {
    const tagCountMap = new Map<string, number>();
    
    skillList.forEach((skill) => {
      (skill.tags || []).forEach((tag) => {
        tagCountMap.set(tag, (tagCountMap.get(tag) || 0) + 1);
      });
    });
    
    const sortedTags = Array.from(tagCountMap.keys()).sort((a, b) => {
      return tagCountMap.get(b)! - tagCountMap.get(a)!;
    });
    
    return [ALL_SKILLS_TAG].concat(sortedTags);
  }, [skillList]);

  useEffect(() => {
    if (!skillTags.includes(activeSkillTag)) {
      setActiveSkillTag(skillTags[0] || ALL_SKILLS_TAG);
    }
  }, [activeSkillTag, skillTags]);

  const handleSkillChange = (skillId: string, checked: boolean) => {

    if (defaultSkills.includes(skillId)) {
      return null;
    }

    setSelectedSkill(prev => {
      if (checked) {
        return [...prev, skillId];
      } else {
        return prev.filter(id => id !== skillId);
      }
    });
  };

  return (
    <>
      <InputGroup className="rounded-4xl p-2 pb-0">
        <InputGroupTextarea 
          className="min-h-30 max-h-60 break-all" 
          aria-invalid={taskContentTooLong}
          placeholder={inputPlaceholder}
          value={taskContent} 
          onChange={(e) => setTaskContent(e.target.value)} 
        />
        <InputGroupAddon align="block-end" className="flex w-full flex-col items-stretch gap-2 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
            {/* 模式菜单：对话 / Agent 对话▸ / 项目▸。后两者必须从子菜单选中具体条目。 */}
            <DropdownMenu open={modeMenuOpen} onOpenChange={setModeMenuOpen}>
              <DropdownMenuTrigger asChild>
                <Button
                  size="sm"
                  variant="outline"
                  className={cn(
                    "rounded-full max-w-[220px] sm:max-w-full",
                    mode !== "chat" ? "text-primary hover:text-primary" : ""
                  )}
                >
                  <ModeIcon className="size-4" />
                  <span className="line-clamp-1 break-all text-ellipsis hidden sm:block">{modeLabel}</span>
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="start" className="min-w-[200px]">
                <DropdownMenuItem
                  onSelect={() => {
                    setMode("chat")
                    setSelectedAgentId(null)
                    setSelectedProjectId("")
                  }}
                >
                  <IconMessage className="size-4" />
                  对话
                </DropdownMenuItem>

                <DropdownMenuSub>
                  <DropdownMenuSubTrigger className="w-full">
                    <IconRobot className="size-4" />
                    Agent 对话
                  </DropdownMenuSubTrigger>
                  <DropdownMenuPortal>
                    <DropdownMenuSubContent className="max-h-72 min-w-[220px] overflow-y-auto">
                      {agents.length === 0 ? (
                        <div className="px-3 py-3 text-sm text-muted-foreground">
                          暂无可用 Agent
                        </div>
                      ) : (
                        agents.map((agent) => (
                          <DropdownMenuItem key={agent.id} onSelect={() => handlePickAgent(agent)}>
                            <IconRobot className="size-4" />
                            <span className="min-w-0 flex-1 truncate">
                              {agent.display_name || agent.name}
                            </span>
                            {agent.user_id == null && (
                              <span className="shrink-0 text-[10px] text-muted-foreground">平台</span>
                            )}
                          </DropdownMenuItem>
                        ))
                      )}
                    </DropdownMenuSubContent>
                  </DropdownMenuPortal>
                </DropdownMenuSub>

                <DropdownMenuSub>
                  <DropdownMenuSubTrigger className="w-full">
                    <IconFolder className="size-4" />
                    项目
                  </DropdownMenuSubTrigger>
                  <DropdownMenuPortal>
                    <DropdownMenuSubContent className="max-h-72 min-w-[220px] overflow-y-auto">
                      {projects.length === 0 ? (
                        <div className="px-3 py-3 text-sm text-muted-foreground">
                          暂无项目
                        </div>
                      ) : (
                        projects.map((project) => (
                          <DropdownMenuItem
                            key={project.id}
                            onSelect={() => handlePickProject(project.id || "")}
                          >
                            <IconFolder className="size-4" />
                            <span className="min-w-0 flex-1 truncate">{project.name}</span>
                          </DropdownMenuItem>
                        ))
                      )}
                    </DropdownMenuSubContent>
                  </DropdownMenuPortal>
                </DropdownMenuSub>
              </DropdownMenuContent>
            </DropdownMenu>

            {/* 对话/项目模式：API Key + 模型（随 API Key 变化重拉）。Agent 模式隐藏两者。 */}
            {(mode === "chat" || mode === "project") && (
              <>
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button size="sm" variant="outline" className="rounded-full max-w-[220px]">
                      <IconSourceCode className="size-4" />
                      <span className="line-clamp-1 break-all text-ellipsis hidden sm:block">
                        {runtimeKeys.find((k) => k.id === selectedApiKeyId)?.name || "API Key"}
                      </span>
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="start" className="min-w-[200px]">
                    {runtimeKeys.length === 0 ? (
                      <div className="px-3 py-2 text-sm text-muted-foreground">暂无可用 Key</div>
                    ) : (
                      runtimeKeys.map((key) => (
                        <DropdownMenuItem
                          key={key.id}
                          onSelect={() => setSelectedApiKeyId(key.id)}
                        >
                          <span className="min-w-0 flex-1 truncate">{key.name || `Key #${key.id}`}</span>
                          {key.id === selectedApiKeyId && <span className="text-xs text-primary">✓</span>}
                        </DropdownMenuItem>
                      ))
                    )}
                  </DropdownMenuContent>
                </DropdownMenu>
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button
                      size="sm"
                      variant="outline"
                      className="max-w-[260px] rounded-full"
                      disabled={selectedApiKeyId == null}
                    >
                      <span className="line-clamp-1 min-w-0 truncate text-ellipsis hidden sm:block">
                        {selectedChatModel?.name || selectedChatModel?.remark || selectedChatModel?.id || "选择模型"}
                      </span>
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent
                    align="start"
                    className="min-w-[300px] p-1"
                  >
                    <div className="relative mb-1">
                      <IconSourceCode className="pointer-events-none absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
                      <Input
                        value={modelSearch}
                        onChange={(event) => setModelSearch(event.target.value)}
                        onKeyDown={(event) => event.stopPropagation()}
                        placeholder="搜索模型…"
                        className="h-8 pl-8"
                      />
                    </div>
                    <div className="max-h-[min(360px,var(--radix-dropdown-menu-content-available-height))] overflow-y-auto">
                    {chatModels.length === 0 ? (
                      <div className="px-3 py-2 text-sm text-muted-foreground">当前 Key 暂无可用模型</div>
                    ) : filteredChatModels.length === 0 ? (
                      <div className="px-3 py-4 text-center text-sm text-muted-foreground">无匹配模型</div>
                    ) : (
                      filteredChatModels.map((model) => (
                        <DropdownMenuItem
                          key={model.id}
                          onSelect={() => setSelectedModelId(model.id)}
                          className="items-start gap-3"
                        >
                          <span className="min-w-0 flex-1">
                            <span className="block truncate">
                              {model.name || model.remark || model.id}
                            </span>
                            {(model.name || model.remark) && (
                              <span className="block truncate text-xs text-muted-foreground">{model.id}</span>
                            )}
                            {model.description && (
                              <span className="mt-0.5 block line-clamp-2 text-xs text-muted-foreground">
                                {model.description}
                              </span>
                            )}
                          </span>
                          {model.id === selectedModelId && <span className="shrink-0 text-xs text-primary">✓</span>}
                        </DropdownMenuItem>
                      ))
                    )}
                    </div>
                  </DropdownMenuContent>
                </DropdownMenu>
              </>
            )}

            {/* 项目模式额外：MCP + 技能。 */}
            {mode === "project" && (
              <>
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button size="sm" variant="outline" className="rounded-full">
                      <IconSourceCode className="size-4" />
                      <span className="hidden sm:block">
                        MCP{selectedMcp.length > 0 ? ` · ${selectedMcp.length}` : ""}
                      </span>
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="start" className="w-72 p-2">
                    <EditorResourcePicker
                      label="MCP 服务"
                      items={availableMcp}
                      selected={selectedMcp}
                      onChange={setSelectedMcp}
                    />
                  </DropdownMenuContent>
                </DropdownMenu>
                <TaskSkillSelector
                  open={skillPopoverOpen}
                  onOpenChange={setSkillPopoverOpen}
                  selectedSkills={selectedSkill}
                  skills={skillList}
                  skillTags={skillTags}
                  activeSkillTag={activeSkillTag}
                  onActiveSkillTagChange={setActiveSkillTag}
                  onSkillChange={handleSkillChange}
                  triggerClassName="rounded-full"
                  labelClassName="hidden sm:block"
                />
              </>
            )}
          </div>
          <div className="flex shrink-0 flex-row justify-end gap-2 self-end sm:self-auto">
            {!IS_OFFLINE_EDITION && (
              <VoiceInputButton
                disabled={false}
                onTextRecognized={(text) => setTaskContent(text)}
              />
            )}
            <Button size="sm" className="rounded-full" disabled={creatingTask || taskContentTooLong} onClick={handleExecuteButtonClick}>
              <span className="hidden sm:block">
                {mode === "chat" || mode === "agent" ? "发送" : t("taskWorkflow.input.execute")}
              </span>
              {creatingTask ? <Spinner /> : <IconSend />}
            </Button>
          </div>
        </InputGroupAddon>
      </InputGroup>
      {agentExecution && (
        <div className="mt-3 rounded-xl border bg-card p-4 shadow-sm">
          <div className="mb-2 flex items-center gap-2 text-sm font-medium">
            <IconRobot className="size-4 text-primary" />
            {selectedAgent?.display_name || selectedAgent?.name || "Agent"}
            {agentExecution.status === "running" && <Spinner className="size-4 animate-spin" />}
          </div>
          <div className="whitespace-pre-wrap text-sm leading-6">
            {agentExecution.content || (agentExecution.status === "running" ? "Agent 正在执行…" : "")}
          </div>
          {agentExecution.error && <div className="mt-2 text-xs text-destructive">{agentExecution.error}</div>}
        </div>
      )}
      {taskContentTooLong && (
        <div className="mt-1 px-1 text-xs text-destructive">
          {t("taskWorkflow.input.contentTooLongInline", {
            overCount: taskContentLength - MAX_TASK_CONTENT_LENGTH,
            maxCount: MAX_TASK_CONTENT_LENGTH,
          })}
        </div>
      )}

      <StartDevelopTaskDialog
        open={dialogOpen}
        onOpenChange={setDialogOpen}
        project={selectedProject || undefined}
        initialMessage={taskContent}
      />

      <input
        type="file"
        ref={fileInputRef}
        className="hidden"
        accept=".zip"
        onChange={handleZipFileSelect}
      />

      <Dialog open={uploadDialogOpen} onOpenChange={(open) => {
        if (!uploadingZip) {
          setUploadDialogOpen(open);
          if (!open) setSelectedZipFile(null);
        }
      }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t("taskWorkflow.input.uploadZipTitle")}</DialogTitle>
          </DialogHeader>
          <div className="flex items-center gap-2 p-3 border rounded-lg bg-muted/50">
            <IconUpload className="size-5 text-muted-foreground" />
            <span className="text-sm truncate">
              {selectedZipFile?.name || t("taskWorkflow.input.noFileSelected")}
            </span>
            {selectedZipFile && (
              <Badge variant="outline" className="ml-auto">
                {(selectedZipFile.size / 1024 / 1024).toFixed(2)} MB
              </Badge>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => {
              setUploadDialogOpen(false);
              setSelectedZipFile(null);
            }} disabled={uploadingZip}>
              {t("taskWorkflow.dialog.params.cancel")}
            </Button>
            <Button onClick={handleZipUpload} disabled={uploadingZip || !selectedZipFile}>
              {uploadingZip && <Spinner />}
              {t("taskWorkflow.input.upload")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <TaskConcurrentLimitDialog
        open={limitDialogOpen}
        onOpenChange={setLimitDialogOpen}
      />
    </>
  );
}
