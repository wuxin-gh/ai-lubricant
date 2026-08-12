import TeamManagerModels from "./models"
import TeamManagerOIDC from "./oidc"

// 宿主机 / 系统镜像分区已移除：任务运行时改为选择 agent-compose 节点，节点由
// 平台管理端（/manager/nodes）负责入驻/审批/分配。团队设置只保留模型与 OIDC。
export default function TeamManagerSettings() {
  return (
    <div className="flex w-full flex-col gap-4">
      <TeamManagerModels />
      <TeamManagerOIDC />
    </div>
  )
}
