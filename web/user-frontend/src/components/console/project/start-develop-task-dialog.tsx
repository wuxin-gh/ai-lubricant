import { ConstsGitPlatform, type DomainProject, type DomainBranch, type DomainSkillListItem } from "@/api/Api"
import { useCommonData } from "@/components/console/data-provider"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Textarea } from "@/components/ui/textarea"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Spinner } from "@/components/ui/spinner"
import ModelMultiSelect from "@/components/console/task/model-multi-select"
import { MAX_TASK_CONTENT_LENGTH } from "@/components/console/task/task-content-limit"
import { selectPreferredTaskModel } from "@/utils/common"
import { defaultSkills } from "@/utils/config"
import { apiRequest } from "@/utils/requestUtils"
import { cn } from "@/lib/utils"
import { IconChevronDown, IconSparkles } from "@tabler/icons-react"
import { useState, useEffect, useMemo, useRef, useCallback } from "react"
import { useNavigate } from "react-router-dom"
import { toast } from "sonner"
import { TaskConcurrentLimitDialog } from "@/components/console/task/task-concurrent-limit-dialog"
import { ALL_SKILLS_TAG, TaskSkillSelector } from "@/components/console/task/task-skill-selector"
import { filterSelectableSkillIds } from "@/components/console/task/task-skill-selection"
import { listProjectEditors, createProjectEditorSession, listParentKeys, type EditorInstance, type ParentKeyItem } from "@/api/editorClient"
import { useTranslation } from "react-i18next"

type DomainSkill = DomainSkillListItem & { tags?: string[] }

interface StartDevelopTaskDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  project?: DomainProject
  initialMessage?: string
}

export default function StartDevelopTaskDialog({
  open,
  onOpenChange,
  project,
  initialMessage = ""
}: StartDevelopTaskDialogProps) {
  const navigate = useNavigate()
  const [submitting, setSubmitting] = useState<boolean>(false)
  const [limitDialogOpen, setLimitDialogOpen] = useState(false)
  const [branches, setBranches] = useState<string[]>([])
  const [selectedBranch, setSelectedBranch] = useState<string>('main')
  const [loadingBranches, setLoadingBranches] = useState<boolean>(false)
  const [branchFetchFailed, setBranchFetchFailed] = useState<boolean>(false)
  const [userMessage, setUserMessage] = useState<string>('')
  const [selectedModelIds, setSelectedModelIds] = useState<string[]>([])
  const [parentKeys, setParentKeys] = useState<ParentKeyItem[]>([])
  const [selectedParentKeyId, setSelectedParentKeyId] = useState<string>('')
  const [maxRequests, setMaxRequests] = useState<string>('')
  const [maxTotalTokens, setMaxTotalTokens] = useState<string>('')
  const [expiresAt, setExpiresAt] = useState<string>('')
  const [advancedOptionsOpen, setAdvancedOptionsOpen] = useState(false)
  const [skillPopoverOpen, setSkillPopoverOpen] = useState(false)
  const [selectedSkill, setSelectedSkill] = useState<string[]>(defaultSkills)
  const [skillList, setSkillList] = useState<DomainSkill[]>([])
  const [activeSkillTag, setActiveSkillTag] = useState(ALL_SKILLS_TAG)
  const [projectEditors, setProjectEditors] = useState<EditorInstance[]>([])
  const [selectedEditorId, setSelectedEditorId] = useState<string>('')
  const [codexInstallationId, setCodexInstallationId] = useState<string>('')
  const { models, subscription } = useCommonData()
  const { t } = useTranslation()
  const branchRequestIdRef = useRef(0)
  const branchTouchedRef = useRef(false)
  const prevOpenRef = useRef(false)
  const selectedEditor = useMemo(
    () => projectEditors.find((item) => item.id === selectedEditorId),
    [projectEditors, selectedEditorId]
  )
  const userMessageLength = userMessage.length
  const userMessageTooLong = userMessageLength > MAX_TASK_CONTENT_LENGTH
  const branchSourceKey = useMemo(() => {
    if (!project?.id) return ""
    return [
      project.id,
      project.platform,
      project.git_identity_id || "",
      project.full_name || "",
      project.repo_url || "",
    ].join(":")
  }, [project?.id, project?.platform, project?.git_identity_id, project?.full_name, project?.repo_url])

  const selectBranch = (branch: string) => {
    branchTouchedRef.current = true
    setSelectedBranch(branch)
  }

  const fetchBranches = useCallback(async () => {
    const requestId = ++branchRequestIdRef.current
    branchTouchedRef.current = false

    if (!project?.git_identity_id || !project?.repo_url) {
      setBranches([])
      setBranchFetchFailed(false)
      setLoadingBranches(false)
      return
    }

    if (project.platform === ConstsGitPlatform.GitPlatformInternal) {
      setSelectedBranch('')
      setBranches([])
      setBranchFetchFailed(false)
      return
    }

    setLoadingBranches(true)
    setBranchFetchFailed(false)
    setBranches([])
    setSelectedBranch('main')
    
    try {
      const escapedRepoFullName = project?.full_name || ''
      
      if (!escapedRepoFullName) {
        if (requestId === branchRequestIdRef.current) {
          setBranchFetchFailed(true)
          setLoadingBranches(false)
        }
        return
      }

      const encodedRepoName = encodeURIComponent(escapedRepoFullName)

      await apiRequest('v1UsersGitIdentitiesBranchesDetail', {}, [project.git_identity_id, encodedRepoName], (resp) => {
        if (requestId !== branchRequestIdRef.current) return

        if (resp.code === 0 && resp.data) {
          const branchList = resp.data.map((b: DomainBranch) => b.name || '').filter(Boolean)
          setBranches(branchList)

          if (branchList.length === 0) {
            setBranchFetchFailed(true)
            if (!branchTouchedRef.current) {
              setSelectedBranch('main')
            }
            return
          }
          
          if (!branchTouchedRef.current) {
            if (branchList.includes('main')) {
              setSelectedBranch('main')
            } else if (branchList.includes('master')) {
              setSelectedBranch('master')
            } else if (branchList.length > 0) {
              setSelectedBranch(branchList[0])
            }
          }
        } else {
          setBranchFetchFailed(true)
          if (!branchTouchedRef.current) {
            setSelectedBranch('main')
          }
          toast.error(t("consoleProject.startTask.toast.fetchBranchesFailedWithMessage", { message: resp.message || t("consoleProject.common.unknownError") }))
        }
      })
    } catch (error) {
      console.error('Fetch branches error:', error)
      if (requestId === branchRequestIdRef.current) {
        setBranchFetchFailed(true)
        if (!branchTouchedRef.current) {
          setSelectedBranch('main')
        }
        toast.error(t("consoleProject.startTask.toast.fetchBranchesFailed"))
      }
    } finally {
      if (requestId === branchRequestIdRef.current) {
        setLoadingBranches(false)
      }
    }
  }, [project?.git_identity_id, project?.repo_url, project?.platform, project?.full_name, t])

  useEffect(() => {
    if (open) {
      const justOpened = !prevOpenRef.current
      prevOpenRef.current = true
      if (justOpened) {
        setUserMessage(initialMessage)
        setSelectedModelIds([selectPreferredTaskModel(models, subscription)])
        setSelectedBranch('main')
        setSkillPopoverOpen(false)
        setSelectedSkill(
          skillList.length > 0
            ? filterSelectableSkillIds(defaultSkills, skillList)
            : defaultSkills
        )
        setActiveSkillTag(ALL_SKILLS_TAG)
        setCodexInstallationId('')
        setSelectedParentKeyId('')
        setMaxRequests('')
        setMaxTotalTokens('')
        setExpiresAt('')
      }
    } else {
      prevOpenRef.current = false
      branchRequestIdRef.current += 1
      setSkillPopoverOpen(false)
    }
  }, [open, models, subscription, skillList])

  useEffect(() => {
    if (!open || !project?.id) {
      setProjectEditors([])
      setSelectedEditorId('')
      return
    }
    let active = true
    void listProjectEditors(project.id).then((rows) => {
      if (!active) return
      setProjectEditors(rows)
      setSelectedEditorId((current) => current && rows.some((item) => item.id === current) ? current : rows[0]?.id || '')
    }).catch(() => { if (active) setProjectEditors([]) })
    return () => { active = false }
  }, [open, project?.id])

  // 一 session 一 key：建会话时必须选父 Key，子 Key 由后端派生。
  useEffect(() => {
    if (!open) {
      setParentKeys([])
      return
    }
    let active = true
    void listParentKeys().then((rows) => {
      if (!active) return
      const usable = rows.filter((key) => !key.disabled)
      setParentKeys(usable)
      setSelectedParentKeyId((current) => current && usable.some((key) => String(key.id) === current) ? current : (usable[0] ? String(usable[0].id) : ''))
    }).catch(() => { if (active) setParentKeys([]) })
    return () => { active = false }
  }, [open])

  useEffect(() => {
    if (!open) {
      return
    }

    if (skillList.length === 0) {
      apiRequest("v1SkillsList", {}, [], (resp) => {
        if (resp.code === 0) {
          const skills = resp.data || []
          setSkillList(skills)
          setSelectedSkill((prev) => filterSelectableSkillIds(prev, skills))
        } else {
          toast.error(resp.message || t("taskWorkflow.toast.fetchSkillsFailed"))
        }
      })
      return
    }

    setSelectedSkill((prev) => filterSelectableSkillIds(prev, skillList))
  }, [open, skillList, skillList.length, t])

  useEffect(() => {
    if (!open || !branchSourceKey) return
    fetchBranches()
  }, [open, branchSourceKey, fetchBranches])

  const skillTags = useMemo(() => {
    const tagCountMap = new Map<string, number>()

    skillList.forEach((skill) => {
      (skill.tags || []).forEach((tag) => {
        tagCountMap.set(tag, (tagCountMap.get(tag) || 0) + 1)
      })
    })

    const sortedTags = Array.from(tagCountMap.keys()).sort(
      (a, b) => (tagCountMap.get(b) || 0) - (tagCountMap.get(a) || 0)
    )

    return [ALL_SKILLS_TAG, ...sortedTags]
  }, [skillList])

  useEffect(() => {
    if (!skillTags.includes(activeSkillTag)) {
      setActiveSkillTag(skillTags[0] || ALL_SKILLS_TAG)
    }
  }, [activeSkillTag, skillTags])

  const handleSkillChange = (skillId: string, checked: boolean) => {
    if (defaultSkills.includes(skillId)) {
      return
    }

    setSelectedSkill((prev) => {
      if (checked) {
        return prev.includes(skillId) ? prev : [...prev, skillId]
      }
      return prev.filter((id) => id !== skillId)
    })
  }

  const handleSubmit = async () => {
    if (!userMessage.trim()) {
      toast.error(t("consoleProject.startTask.toast.contentRequired"))
      return
    }

    if (userMessageTooLong) {
      toast.error(t("consoleProject.startTask.toast.contentTooLong", { max: MAX_TASK_CONTENT_LENGTH }))
      return
    }

    if (!project?.id) {
      toast.error("缺少项目信息")
      return
    }

    if (!selectedEditorId || !selectedEditor) {
      toast.error("请选择一个编辑器；任务会在该编辑器下创建会话")
      return
    }

    if (!selectedParentKeyId) {
      toast.error("请选择父 API Key；会话会派生一把独立的子 Key")
      return
    }

    if (selectedModelIds.length === 0) {
      toast.error("请至少选择一个大模型")
      return
    }

    // Codex 会话必须预注册 installation_id + 首条消息，网关据此绑定 provider thread。
    if (selectedEditor.provider === "codex" && !codexInstallationId.trim()) {
      toast.error("Codex 编辑器需要填写 installation_id")
      return
    }

    const usageLimit: { max_requests?: number; max_total_tokens?: number } = {}
    const parsedRequests = Number(maxRequests)
    if (maxRequests.trim() && Number.isFinite(parsedRequests) && parsedRequests > 0) {
      usageLimit.max_requests = Math.floor(parsedRequests)
    }
    const parsedTokens = Number(maxTotalTokens)
    if (maxTotalTokens.trim() && Number.isFinite(parsedTokens) && parsedTokens > 0) {
      usageLimit.max_total_tokens = Math.floor(parsedTokens)
    }
    const expiresEpoch = expiresAt.trim() ? Math.floor(new Date(expiresAt).getTime() / 1000) : NaN

    setSubmitting(true)
    try {
      const session = await createProjectEditorSession(project.id, selectedEditorId, {
        parent_api_key_id: Number(selectedParentKeyId),
        // 一个 session 携带整组模型，运行时在其中切换；第一个为初始激活模型。
        models: selectedModelIds,
        model: selectedModelIds[0],
        ...(Object.keys(usageLimit).length ? { usage_limit: usageLimit } : {}),
        ...(Number.isFinite(expiresEpoch) && expiresEpoch > 0 ? { expires_at: expiresEpoch } : {}),
        first_content: userMessage.trim(),
        ...(selectedEditor.provider === "codex"
          ? { expected_client_id: codexInstallationId.trim() }
          : {}),
      })
      toast.success("会话已创建")
      onOpenChange(false)
      navigate(`/console/editor/${selectedEditorId}/session/${session.id}`)
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "创建会话失败")
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <>
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex max-h-[90vh] flex-col overflow-hidden">
        <DialogHeader className="shrink-0">
          <DialogTitle>{t("consoleProject.startTask.title")}</DialogTitle>
        </DialogHeader>
        
        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto pr-1">
          <div className="space-y-2">
            <Label>{t("consoleProject.startTask.project")}</Label>
            <Input 
              value={project?.name || '-'} 
              readOnly 
              className="bg-muted break-all"
            />
          </div>
          {(project?.platform !== ConstsGitPlatform.GitPlatformInternal) && (
            <div className="space-y-2">
              <Label>{t("consoleProject.startTask.branch")}</Label>
              {loadingBranches ? (
                <div className="flex h-10 items-center gap-2 rounded-md border px-3 text-sm text-muted-foreground">
                  <Spinner className="size-4" />
                  <span>{t("consoleProject.common.loading")}</span>
                </div>
              ) : branchFetchFailed || branches.length === 0 ? (
                <Input
                  value={selectedBranch}
                  onChange={(e) => selectBranch(e.target.value)}
                  placeholder={t("consoleProject.startTask.branchPlaceholder")}
                  required
                />
              ) : (
                <Select value={selectedBranch} onValueChange={selectBranch}>
                  <SelectTrigger className="w-full">
                    <SelectValue placeholder={t("consoleProject.startTask.selectBranch")} />
                  </SelectTrigger>
                  <SelectContent className="break-all">
                    {branches.map((branch) => (
                      <SelectItem key={branch} value={branch}>
                        {branch}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              )}
            </div>
          )}
          <div className="space-y-2">
            <Label>编辑器</Label>
            {projectEditors.length === 0 ? (
              <div className="flex items-center justify-between gap-2 rounded-md border px-3 py-2 text-sm text-muted-foreground">
                <span>该项目还没有编辑器</span>
                <Button type="button" variant="outline" size="sm" onClick={() => { onOpenChange(false); navigate(`/console/project/${project?.id}?tab=editors`) }}>
                  去创建编辑器
                </Button>
              </div>
            ) : (
              <Select value={selectedEditorId} onValueChange={setSelectedEditorId}>
                <SelectTrigger className="w-full">
                  <SelectValue placeholder="选择编辑器" />
                </SelectTrigger>
                <SelectContent>
                  {projectEditors.map((editor) => (
                    <SelectItem key={editor.id} value={editor.id}>
                      <div className="flex items-center gap-2">
                        <span>{editor.name || editor.id}</span>
                        <Badge variant="outline">{editor.provider}</Badge>
                      </div>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            )}
            {selectedEditor ? (
              <p className="text-xs text-muted-foreground">
                「启动」会在该编辑器下创建一个 session，并继承其 provider、分支、节点与工具配置。
              </p>
            ) : null}
            {selectedEditor?.provider === "codex" ? (
              <div className="space-y-2">
                <Label>Codex installation_id</Label>
                <Input value={codexInstallationId} onChange={(event) => setCodexInstallationId(event.target.value)} placeholder="来自 Codex 请求 metadata，网关据此绑定 thread" />
              </div>
            ) : null}
          </div>
          <div className="space-y-2">
            <Label>{t("consoleProject.startTask.model")}</Label>
            <ModelMultiSelect
              models={models}
              selectedModelIds={selectedModelIds}
              setSelectedModelIds={setSelectedModelIds}
              subscription={subscription}
            />
            <p className="text-xs text-muted-foreground">可多选；会话会携带整组模型，运行时可切换。</p>
          </div>
          <div className="space-y-2">
            <Label>父 API Key</Label>
            {parentKeys.length === 0 ? (
              <div className="rounded-md border px-3 py-2 text-sm text-muted-foreground">暂无可用的父 API Key</div>
            ) : (
              <Select value={selectedParentKeyId} onValueChange={setSelectedParentKeyId}>
                <SelectTrigger className="w-full">
                  <SelectValue placeholder="选择父 API Key" />
                </SelectTrigger>
                <SelectContent>
                  {parentKeys.map((key) => (
                    <SelectItem key={key.id} value={String(key.id)}>
                      <div className="flex items-center gap-2">
                        <span>{key.name}</span>
                        <Badge variant="outline">{key.source}</Badge>
                        <span className="text-xs text-muted-foreground">{key.key_masked}</span>
                      </div>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            )}
            <p className="text-xs text-muted-foreground">会话会从该父 Key 派生一把独立的子 Key（一会话一 Key）。</p>
          </div>
          <Collapsible
            open={advancedOptionsOpen}
            onOpenChange={setAdvancedOptionsOpen}
            className="rounded-lg border"
          >
            <CollapsibleTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                className="flex h-auto w-full items-center justify-between rounded-lg px-3 py-2 text-sm hover:bg-transparent aria-expanded:bg-transparent"
              >
                <span className="font-medium">{t("consoleProject.startTask.advancedOptions")}</span>
                <IconChevronDown
                  className={cn(
                    "size-4 text-muted-foreground transition-transform",
                    advancedOptionsOpen && "rotate-180"
                  )}
                />
              </Button>
            </CollapsibleTrigger>
            <CollapsibleContent className="space-y-4 border-t px-3 py-3">
              <div className="space-y-2">
                <Label>{t("taskWorkflow.skill.label")}</Label>
                <TaskSkillSelector
                  open={skillPopoverOpen}
                  onOpenChange={setSkillPopoverOpen}
                  selectedSkills={selectedSkill}
                  skills={skillList}
                  skillTags={skillTags}
                  activeSkillTag={activeSkillTag}
                  onActiveSkillTagChange={setActiveSkillTag}
                  onSkillChange={handleSkillChange}
                  triggerClassName="w-full justify-start rounded-md"
                />
              </div>
              <div className="space-y-2">
                <Label>子 API Key 额度（留空 = 继承父 Key）</Label>
                <div className="grid gap-2 sm:grid-cols-2">
                  <Input type="number" min={0} value={maxRequests} onChange={(event) => setMaxRequests(event.target.value)} placeholder="请求数上限 max_requests" />
                  <Input type="number" min={0} value={maxTotalTokens} onChange={(event) => setMaxTotalTokens(event.target.value)} placeholder="Token 总量上限 max_total_tokens" />
                </div>
                <Input type="datetime-local" value={expiresAt} onChange={(event) => setExpiresAt(event.target.value)} placeholder="有效期" />
              </div>
            </CollapsibleContent>
          </Collapsible>
          <div className="space-y-2">
            <Label>{t("consoleProject.startTask.content")}</Label>
            <div className="space-y-1">
              <Textarea
                value={userMessage}
                onChange={(e) => setUserMessage(e.target.value)}
                placeholder={t("consoleProject.startTask.contentPlaceholder")}
                rows={4}
                className="min-h-32 max-h-60 resize-none overflow-y-auto break-all field-sizing-fixed"
                aria-invalid={userMessageTooLong}
              />
              {userMessageTooLong && (
                <div className="px-1 text-xs text-destructive">
                  {t("consoleProject.startTask.contentTooLong", {
                    over: userMessageLength - MAX_TASK_CONTENT_LENGTH,
                    max: MAX_TASK_CONTENT_LENGTH,
                  })}
                </div>
              )}
            </div>
          </div>
        </div>

        <DialogFooter className="shrink-0 border-t pt-4">
          <Button 
            onClick={handleSubmit}
            disabled={submitting || userMessageTooLong}
          >
            {submitting ? <Spinner /> : <IconSparkles className="size-4" />}
            {t("consoleProject.startTask.start")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
    <TaskConcurrentLimitDialog
      open={limitDialogOpen}
      onOpenChange={setLimitDialogOpen}
    />
    </>
  )
}
