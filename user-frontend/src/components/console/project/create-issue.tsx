import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { useEffect, useState } from "react"
import { apiRequest } from "@/utils/requestUtils"
import { toast } from "sonner"
import { IconLoader } from "@tabler/icons-react"
import MarkdownEditor from "@/components/common/markdown-editor"

interface CreateIssueDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  projectId: string
  onSuccess?: () => void
}

type IssueType = "requirement" | "bug"

export default function CreateIssueDialog({ open, onOpenChange, projectId, onSuccess }: CreateIssueDialogProps) {
  const [type, setType] = useState<IssueType>("requirement")
  const [priority, setPriority] = useState("2")
  const [title, setTitle] = useState("")
  const [body, setBody] = useState("")
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    if (!open) {
      setType("requirement")
      setPriority("2")
      setTitle("")
      setBody("")
    }
  }, [open])

  const handleSave = async () => {
    if (!title.trim()) {
      toast.error("请输入标题")
      return
    }
    if (!body.trim()) {
      toast.error(type === "bug" ? "请描述问题现象和复现方式" : "请输入需求描述")
      return
    }
    setLoading(true)
    await apiRequest("v1UsersProjectsIssuesCreate", {
      type,
      title: title.trim(),
      requirement_document: body.trim(),
      priority: Number(priority),
    }, [projectId], (resp) => {
      if (resp.code === 0) {
        toast.success(type === "bug" ? "bug 已创建" : "需求已创建")
        onOpenChange(false)
        onSuccess?.()
      } else {
        toast.error(resp.message || "创建失败")
      }
    })
    setLoading(false)
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex max-h-[90vh] w-[92vw] flex-col overflow-hidden sm:max-w-4xl">
        <DialogHeader className="shrink-0"><DialogTitle>添加需求或 bug</DialogTitle></DialogHeader>
        <div className="grid min-h-0 flex-1 gap-4 overflow-y-auto pr-1">
          <div className="grid grid-cols-2 gap-3">
            <div className="grid gap-2">
              <Label>类型</Label>
              <Select value={type} onValueChange={(v) => setType(v as IssueType)} disabled={loading}>
                <SelectTrigger><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="requirement">需求</SelectItem>
                  <SelectItem value="bug">bug</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div className="grid gap-2">
              <Label>优先级</Label>
              <Select value={priority} onValueChange={setPriority} disabled={loading}>
                <SelectTrigger><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="3">高</SelectItem>
                  <SelectItem value="2">中</SelectItem>
                  <SelectItem value="1">低</SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>
          <div className="grid gap-2">
            <Label htmlFor="issue-title">标题</Label>
            <Input id="issue-title" value={title} onChange={(e) => setTitle(e.target.value)}
              placeholder={type === "bug" ? "简述问题" : "简述需求"} disabled={loading} />
          </div>
          <div className="grid gap-2">
            <Label>{type === "bug" ? "问题描述 / 复现方式" : "需求描述"}</Label>
            <MarkdownEditor value={body} onChange={setBody} disabled={loading} className="min-h-96 max-h-[58vh]" />
          </div>
        </div>
        <DialogFooter className="shrink-0 border-t pt-4">
          <Button variant="outline" onClick={() => onOpenChange(false)} disabled={loading}>取消</Button>
          <Button onClick={handleSave} disabled={loading || !title.trim() || !body.trim()}>
            {loading && <IconLoader className="size-4 animate-spin" />}创建
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
