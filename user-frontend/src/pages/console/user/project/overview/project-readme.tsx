import { useCallback, useEffect, useState } from "react"
import { Markdown } from "@/components/common/markdown"
import { apiRequest } from "@/utils/requestUtils"
import { b64decode } from "@/utils/common"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
} from "@/components/ui/empty"
import { Label } from "@/components/ui/label"
import { IconFileText, IconLoader } from "@tabler/icons-react"
import { toast } from "sonner"
import { useTranslation } from "react-i18next"
import type { ProjectReadmeState } from "./use-project-readme"

interface ProjectReadmeProps {
  readme: ProjectReadmeState
}

export default function ProjectReadme({ readme }: ProjectReadmeProps) {
  const { t } = useTranslation()
  const [document, setDocument] = useState({ content: readme.content, path: readme.path })
  const [loadingDocument, setLoadingDocument] = useState(false)

  useEffect(() => {
    setDocument({ content: readme.content, path: readme.path })
  }, [readme.content, readme.path])

  const openRepositoryDocument = useCallback((path: string) => {
    if (!readme.projectId) return
    setLoadingDocument(true)
    apiRequest(
      "v1UsersProjectsTreeBlobDetail",
      { path, ref: readme.ref || undefined },
      [readme.projectId],
      (resp) => {
        if (resp.code === 0 && resp.data?.content) {
          setDocument({ content: b64decode(resp.data.content), path })
        } else {
          toast.error(resp.message || "无法打开仓库文档")
        }
        setLoadingDocument(false)
      },
      () => {
        toast.error("无法打开仓库文档")
        setLoadingDocument(false)
      },
    )
  }, [readme.projectId, readme.ref])

  const header = (
    <div className="px-4 py-2 flex items-center border-b bg-muted/50">
      <Label className="flex items-center h-6">
        <IconFileText className="size-4" />
        {document.path || readme.path || "README"}
        {loadingDocument ? <IconLoader className="ml-2 size-4 animate-spin" /> : null}
      </Label>
    </div>
  )

  if (!readme.loaded) {
    return (
      <div className="flex flex-col border rounded-md w-full max-w-full">
        {header}
        <Empty className="opacity-50">
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <IconLoader className="animate-spin" />
            </EmptyMedia>
            <EmptyDescription>{t("projectOverview.readme.loading")}</EmptyDescription>
          </EmptyHeader>
        </Empty>
      </div>
    )
  }

  if (!document.content) {
    return (
      <div className="flex flex-col border rounded-md w-full max-w-full">
        {header}
        <Empty className="opacity-50">
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <IconFileText />
            </EmptyMedia>
            <EmptyDescription>{t("projectOverview.readme.noDocs")}</EmptyDescription>
          </EmptyHeader>
        </Empty>
      </div>
    )
  }

  return (
    <div className="flex flex-1 flex-col border rounded-md w-full max-w-full">
      {header}
      <div className="p-4">
        <Markdown
          allowHtml
          imageBaseUrl={readme.imageBaseUrl}
          linkBaseUrl={readme.linkBaseUrl}
          sourcePath={document.path}
          onRepositoryLink={openRepositoryDocument}
        >
          {document.content}
        </Markdown>
      </div>
    </div>
  )
}
