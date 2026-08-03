import { Navigate, useParams } from "react-router-dom"

export function ProjectEditorRedirect() {
  const { editorId = "" } = useParams<{ editorId: string }>()
  return <Navigate to={`/console/editor/${encodeURIComponent(editorId)}`} replace />
}

export function ProjectEditorSessionRedirect() {
  const { editorId = "", sessionId = "" } = useParams<{ editorId: string; sessionId: string }>()
  return <Navigate to={`/console/editor/${encodeURIComponent(editorId)}/session/${encodeURIComponent(sessionId)}`} replace />
}
