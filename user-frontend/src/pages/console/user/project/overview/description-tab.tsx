import ProjectReadme from "./project-readme"
import type { ProjectReadmeState } from "./use-project-readme"

interface ProjectOverviewDescriptionTabProps {
  readme: ProjectReadmeState
}

export default function ProjectOverviewDescriptionTab({ readme }: ProjectOverviewDescriptionTabProps) {
  return (
    <div className="flex flex-col flex-1 min-h-0 overflow-auto">
      <ProjectReadme readme={readme} />
    </div>
  )
}
