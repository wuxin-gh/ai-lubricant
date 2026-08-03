import { ConstsProjectIssuePriority, type DomainProjectIssue, type DomainProject } from "@/api/Api"
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { apiRequest } from "@/utils/requestUtils"
import { IconCircleChevronDown, IconCircleChevronsUp, IconCircleChevronUp, IconLoader, IconBug, IconSparkles } from "@tabler/icons-react"
import dayjs from "dayjs"
import { useEffect, useState } from "react"
import { toast } from "sonner"
import MarkdownEditor from "@/components/common/markdown-editor"
import { Input } from "@/components/ui/input"
import IssueMenu from "./issue-menu"
import { Markdown } from "@/components/common/markdown"
import { Badge } from "@/components/ui/badge"
import { useTranslation } from "react-i18next"
import { issueStatusMeta, issueTypeLabel, statusOptionsForType, isPendingConfirmation } from "./issue-meta"

interface ViewIssueDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  issue?: DomainProjectIssue
  projectId: string
  project?: DomainProject
  onSuccess?: () => void
  onTaskCreated?: () => void
}

export default function ViewIssueDialog({
  open,
  onOpenChange,
  issue,
  projectId,
  project,
  onSuccess,
  onTaskCreated,
}: ViewIssueDialogProps) {
  const [loading, setLoading] = useState(false)
  const [issueData, setIssueData] = useState<DomainProjectIssue | undefined>(issue)
  const [isEditingTitle, setIsEditingTitle] = useState(false)
  const [editingTitle, setEditingTitle] = useState("")
  const [isEditingRequirementDocument, setIsEditingRequirementDocument] = useState(false)
  const [editingRequirementDocument, setEditingRequirementDocument] = useState("")
  const [isEditingDesignDocument, setIsEditingDesignDocument] = useState(false)
  const [editingDesignDocument, setEditingDesignDocument] = useState("")
  const { t } = useTranslation()

  const getIssueStatusName = (status?: string) => issueStatusMeta(status).label


  useEffect(() => {
    if (!open) {
      setIsEditingTitle(false)
      setEditingTitle("")
      setIsEditingRequirementDocument(false)
      setEditingRequirementDocument("")
      setIsEditingDesignDocument(false)
      setEditingDesignDocument("")
    }
  }, [open])

  useEffect(() => {
    if (issue) {
      setIssueData(issue)
      setIsEditingTitle(false)
    }
  }, [issue])

  const handleTitleClick = () => {
    setEditingTitle(issueData?.title || "")
    setIsEditingTitle(true)
  }

  const handleTitleSave = async () => {
    if (!issueData?.id || loading) return
    
    const newTitle = editingTitle.trim()
    if (!newTitle || newTitle === issueData.title) {
      setIsEditingTitle(false)
      return
    }

    setLoading(true)
    await apiRequest('v1UsersProjectsIssuesUpdate', { title: newTitle }, [projectId, issueData.id], (resp) => {
      if (resp.code === 0) {
        toast.success(t("consoleProject.issue.detail.toast.titleUpdated"))
        setIssueData({ ...issueData, title: newTitle })
        onSuccess?.()
      } else {
        toast.error(resp.message || t("consoleProject.issue.detail.toast.updateFailed"))
      }
    })
    setLoading(false)
    setIsEditingTitle(false)
  }

  const handleTitleKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter') {
      handleTitleSave()
    } else if (e.key === 'Escape') {
      setIsEditingTitle(false)
    }
  }


  const saveIssueData = async () => {
    if (!issueData?.id || loading) return

    if (editingRequirementDocument) {
      issueData.requirement_document = editingRequirementDocument
    }
    if (editingDesignDocument) {
      issueData.design_document = editingDesignDocument
    }
    
    setLoading(true)
    await apiRequest('v1UsersProjectsIssuesUpdate', issueData, [projectId, issueData?.id], (resp) => {
      if (resp.code === 0) {
        setIsEditingRequirementDocument(false)
        setEditingRequirementDocument("")
        setIsEditingDesignDocument(false)
        setEditingDesignDocument("")
        toast.success(t("consoleProject.issue.detail.toast.saved"))
        onSuccess?.()
      } else {
        toast.error(resp.message || t("consoleProject.issue.detail.toast.saveFailed"))
      }
    })
    setLoading(false)
  }

  const handleStatusChange = async (status: string) => {
    if (!issueData?.id || loading) return

    setLoading(true)
    await apiRequest('v1UsersProjectsIssuesUpdate', { status }, [projectId, issueData?.id], (resp) => {
      if (resp.code === 0) {
        toast.success(t("consoleProject.issue.detail.toast.statusUpdated"))
        setIssueData({ ...issueData, status })
        onSuccess?.()
      } else {
        toast.error(resp.message || t("consoleProject.issue.detail.toast.updateFailed"))
      }
    })
    setLoading(false)
  }

  const handleConfirm = async (approve: boolean) => {
    if (!issueData?.id || loading) return
    setLoading(true)
    await apiRequest('v1UsersProjectsIssuesConfirm', { approve }, [projectId, issueData.id], (resp) => {
      if (resp.code === 0) {
        toast.success(approve ? "已确认" : "已退回修改")
        onSuccess?.()
      } else {
        toast.error(resp.message || t("consoleProject.issue.detail.toast.updateFailed"))
      }
    })
    setLoading(false)
  }

  const handlePriorityChange = async (priority: ConstsProjectIssuePriority) => {
    if (!issueData?.id || loading) return
    
    setLoading(true)
    await apiRequest('v1UsersProjectsIssuesUpdate', { priority }, [projectId, issueData?.id], (resp) => {
      if (resp.code === 0) {
        toast.success(t("consoleProject.issue.detail.toast.priorityUpdated"))
        onSuccess?.()
      } else {
        toast.error(resp.message || t("consoleProject.issue.detail.toast.updateFailed"))
      }
    })
    setLoading(false)
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-[90vw] sm:max-w-[80vw] max-h-[90vh]">
        <DialogHeader>
          <div className="flex items-center gap-2 pr-8">
            <Badge variant={issueData?.type === "bug" ? "destructive" : "outline"}>
              {issueData?.type === "bug" ? <IconBug /> : <IconSparkles />}
              {issueTypeLabel(issueData?.type)}
            </Badge>
            <Badge variant="secondary">{getIssueStatusName(issueData?.status)}</Badge>
          </div>
          <DialogTitle className="text-xl break-all pr-6">
            {isEditingTitle ? (
              <Input
                value={editingTitle}
                onChange={(e) => setEditingTitle(e.target.value)}
                onBlur={handleTitleSave}
                onKeyDown={handleTitleKeyDown}
                autoFocus
                className="text-xl"
                disabled={loading}
              />
            ) : (
              <span
                onClick={handleTitleClick}
                className="cursor-pointer hover:bg-muted py-1 -my-1 rounded transition-colors"
              >
                {issueData?.title || t("consoleProject.issue.untitled")}
              </span>
            )}
          </DialogTitle>
        </DialogHeader>

        <div className="flex flex-row gap-6 max-h-[calc(90vh-120px)]">
          <div className="flex flex-col gap-6 flex-4 overflow-x-auto p-1 -m-1">
            <div className="flex flex-col gap-2">
              <div className="flex flex-row gap-2 items-center">
                <Label className="flex-1">{issueData?.type === "bug" ? "问题描述 / 复现方式" : t("consoleProject.issue.detail.requirement")}</Label>
                {isEditingRequirementDocument ? (
                  <>
                    <Button variant="outline" className="text-xs h-6" size="sm" onClick={() => { 
                      setIsEditingRequirementDocument(false) 
                      setEditingRequirementDocument("")
                    }}>{t("consoleProject.common.cancel")}</Button>
                    <Button variant="default" className="text-xs h-6" size="sm" onClick={() => { saveIssueData() }}>{t("consoleProject.common.save")}</Button>
                  </>
                ) : (
                  <Button variant="outline" className="text-xs h-6" size="sm" onClick={() => { 
                    setEditingRequirementDocument(issueData?.requirement_document || ""); 
                    setIsEditingRequirementDocument(true) 
                  }}>{t("consoleProject.issue.detail.edit")}</Button>
                )}
              </div>
              {isEditingRequirementDocument ? (
                <div className="min-h-100">
                  <MarkdownEditor 
                    value={editingRequirementDocument} 
                    onChange={(value) => { 
                      setEditingRequirementDocument(value)
                    }} />
                </div>
              ) : (
                <div className="border rounded-md p-2 min-h-10 bg-muted/40">
                  <Markdown>{issueData?.requirement_document || t("consoleProject.issue.detail.emptyContent")}</Markdown>
                </div>
              )}
            </div>

            <div className="flex flex-col gap-2">
              <div className="flex flex-row gap-2 items-center">
                <Label className="flex-1">{t("consoleProject.issue.detail.design")}</Label>
                {isEditingDesignDocument ? (
                  <>
                    <Button variant="outline" className="text-xs h-6" size="sm" onClick={() => {
                      setIsEditingDesignDocument(false)
                      setEditingDesignDocument("")
                    }}>{t("consoleProject.common.cancel")}</Button>
                    <Button variant="default" className="text-xs h-6" size="sm" onClick={() => { saveIssueData() }}>{t("consoleProject.common.save")}</Button>
                  </>
                ) : (
                  <Button variant="outline" className="text-xs h-6" size="sm" onClick={() => {
                    setEditingDesignDocument(issueData?.design_document || "");
                    setIsEditingDesignDocument(true)
                  }}>{t("consoleProject.issue.detail.edit")}</Button>
                )}
              </div>
              {isEditingDesignDocument ? (
                <div className="min-h-100">
                  <MarkdownEditor
                    value={editingDesignDocument}
                    onChange={(value) => {
                      setEditingDesignDocument(value)
                    }} />
                </div>
              ) : (
                <div className="border rounded-md p-2 min-h-10 bg-muted/40">
                  <Markdown>{issueData?.design_document || t("consoleProject.issue.detail.emptyContent")}</Markdown>
                </div>
              )}
            </div>

            {isPendingConfirmation(issueData?.status) && (
              <div className="flex flex-row gap-2">
                <Button variant="outline" size="sm" className="flex-1" disabled={loading} onClick={() => handleConfirm(false)}>
                  退回修改
                </Button>
                <Button variant="default" size="sm" className="flex-1" disabled={loading} onClick={() => handleConfirm(true)}>
                  确认通过
                </Button>
              </div>
            )}

            {issueData?.type === "bug" && issueData.bug_reason && (
              <div className="flex flex-col gap-2">
                <Label>Bug 根因</Label>
                <div className="border rounded-md p-2 min-h-10 bg-muted/40 text-sm">
                  <Markdown>{issueData.bug_reason}</Markdown>
                </div>
              </div>
            )}

            {issueData?.resolution_note && (
              <div className="flex flex-col gap-2">
                <Label>完成说明</Label>
                <div className="border rounded-md p-2 min-h-10 bg-muted/40 text-sm">
                  <Markdown>{issueData.resolution_note}</Markdown>
                </div>
              </div>
            )}

            {issueData?.pending_items && issueData.pending_items.length > 0 && (
              <div className="flex flex-col gap-2">
                <Label>待确认项</Label>
                <div className="flex flex-col gap-1">
                  {issueData.pending_items.map((item, i) => (
                    <div key={item.id || i} className="flex flex-row gap-2 items-start text-sm border rounded px-2 py-1">
                      <span className={item.status === "resolved" ? "line-through text-muted-foreground flex-1" : "flex-1"}>{item.content}</span>
                      <Badge variant={item.status === "resolved" ? "secondary" : "outline"} className="text-xs shrink-0">
                        {item.status === "resolved" ? "已解决" : "待确认"}
                      </Badge>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
          <div className="flex flex-col gap-6 flex-1 overflow-y-auto pr-2">
            <div className="flex flex-col gap-2">
              <Label>{t("consoleProject.issue.detail.status")}</Label>
              <Select value={issueData?.status} onValueChange={handleStatusChange} disabled={loading}>
                <SelectTrigger className="w-full">
                  {loading ? <IconLoader className="size-4 animate-spin" /> : <SelectValue placeholder={t("consoleProject.issue.detail.selectStatus")} />}
                </SelectTrigger>
                <SelectContent>
                  {statusOptionsForType(issueData?.type).map((opt) => (
                    <SelectItem key={opt.value} value={opt.value}>{opt.label}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>

            <div className="flex flex-col gap-2">
              <Label>{t("consoleProject.issue.detail.priority")}</Label>
              <Select value={issueData?.priority?.toString()} onValueChange={(value) => { handlePriorityChange(parseInt(value, 10) as ConstsProjectIssuePriority)}} disabled={loading}>
                <SelectTrigger className="w-full">
                  {loading ? <IconLoader className="size-4 animate-spin" /> : <SelectValue placeholder={t("consoleProject.issue.detail.selectPriority")} />}
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={ConstsProjectIssuePriority.ProjectIssuePriorityThree.toString()}>
                    <IconCircleChevronsUp className="text-primary" />
                    {t("consoleProject.issue.priority.highShort")}
                  </SelectItem>
                  <SelectItem value={ConstsProjectIssuePriority.ProjectIssuePriorityTwo.toString()}>
                    <IconCircleChevronUp className="text-primary" />
                    {t("consoleProject.issue.priority.mediumShort")}
                  </SelectItem>
                  <SelectItem value={ConstsProjectIssuePriority.ProjectIssuePriorityOne.toString()}>
                    <IconCircleChevronDown />
                    {t("consoleProject.issue.priority.lowShort")}
                  </SelectItem>
                </SelectContent>
              </Select>
            </div>

            <div className="flex flex-col gap-3 text-sm">
              <Label>{t("consoleProject.issue.detail.creator")}</Label>
              <div className="flex flex-row gap-2 items-center">
                <Avatar className="size-5">
                  <AvatarImage src={issueData?.user?.avatar_url || "/logo-light.png"} />
                  <AvatarFallback>{(issueData?.user?.name || "-").charAt(0).toUpperCase()}</AvatarFallback>
                </Avatar>
                <span>{issueData?.user?.name || t("consoleProject.issue.detail.unknownUser")}</span>
              </div>
            </div>
            
            <div className="flex flex-col gap-3 text-sm">
              <Label>{t("consoleProject.issue.detail.createdTime")}</Label>
              <span>{issueData?.created_at ? dayjs(issueData?.created_at * 1000).format("YYYY-MM-DD HH:mm") : "-"}</span>
            </div>

            <div className="flex flex-row gap-2 border rounded-md px-2 py-1 bg-muted/30">
              <Label className="flex-1">{t("consoleProject.issue.detail.moreActions")}</Label>
              <IssueMenu issue={issueData} projectId={projectId} project={project} onTaskCreated={onTaskCreated} />
            </div>

          </div>
        </div>
      </DialogContent>
    </Dialog>
  )
}
