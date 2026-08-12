/**
 * 资源中心共享壳。
 *
 * 用户侧 `/console/mcp` 与管理侧 `/manager/resources` 复用同一布局：统一标题、
 * 描述、顶层 Tabs、`?tab=` URL 同步。两侧只传各自可见的 Tab 与 children，数据与
 * 写权限仍按各自 API 隔离。管理侧多一个「配置」Tab，用户侧多一个「我的工具」Tab。
 *
 * `市场` 是一个顶层 Tab，内部再用 ResourceMarketTabs 展示 MCP/Skill/插件/项目提示词
 * 四个子类，并把二级选择同步到 `?market=`。
 */
import { type ReactNode, useEffect } from "react"
import { useSearchParams } from "react-router-dom"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"

export type ResourceCenterSection =
  | "mcp"
  | "skills"
  | "plugins"
  | "prompts"
  | "market"
  | "tools"
  | "configuration"

export type MarketSection = "mcp" | "skills" | "plugins" | "prompts"

export interface ResourceCenterTab {
  value: ResourceCenterSection
  label: string
  content: ReactNode
}

export interface ResourceCenterShellProps {
  title: ReactNode
  description: ReactNode
  tabs: ResourceCenterTab[]
  defaultTab: ResourceCenterSection
  actions?: ReactNode
  /** 市场子 Tab 内容；仅当 tabs 含 market 时生效。 */
  marketTabs?: ResourceMarketTab[]
  defaultMarket?: MarketSection
  /** 页面外壳样式：用户侧无外层 AdminPage，管理侧已自带 AdminPage。 */
  variant?: "user" | "manager"
}

export interface ResourceMarketTab {
  value: MarketSection
  label: string
  content: ReactNode
}

export function ResourceCenterShell({
  title,
  description,
  tabs,
  defaultTab,
  actions,
  marketTabs,
  defaultMarket = "mcp",
}: ResourceCenterShellProps) {
  const [searchParams, setSearchParams] = useSearchParams()
  const initial = searchParams.get("tab")
  const initialMarket = searchParams.get("market")
  const activeTab: ResourceCenterSection =
    tabs.some((t) => t.value === initial) ? (initial as ResourceCenterSection) : defaultTab
  const activeMarket: MarketSection =
    marketTabs?.some((t) => t.value === initialMarket) && initialMarket
      ? (initialMarket as MarketSection)
      : defaultMarket

  useEffect(() => {
    const next = searchParams.get("tab")
    if (next && tabs.some((t) => t.value === next) && next !== activeTab) {
      // 仅同步，不触发渲染循环；Tabs 受控切换由 onValueChange 处理。
    }
  }, [searchParams, tabs, activeTab])

  const onTabChange = (value: string) => {
    const params = new URLSearchParams(searchParams)
    if (value === defaultTab && !params.get("market")) {
      params.delete("tab")
    } else {
      params.set("tab", value)
    }
    if (value !== "market") params.delete("market")
    setSearchParams(params, { replace: true })
  }

  const onMarketChange = (value: string) => {
    const params = new URLSearchParams(searchParams)
    if (value === defaultMarket) {
      params.delete("market")
    } else {
      params.set("market", value)
    }
    setSearchParams(params, { replace: true })
  }

  return (
    <div className="flex h-full min-h-0 w-full flex-col gap-4 py-4">
      <div className="flex shrink-0 items-start justify-between gap-4">
        <div>
          <div className="text-lg font-semibold leading-none">{title}</div>
          <p className="mt-2 text-sm text-muted-foreground">{description}</p>
        </div>
        {actions ? <div className="flex shrink-0 gap-2">{actions}</div> : null}
      </div>

      <Tabs value={activeTab} onValueChange={onTabChange}>
        <TabsList>
          {tabs.map((tab) => (
            <TabsTrigger key={tab.value} value={tab.value}>{tab.label}</TabsTrigger>
          ))}
        </TabsList>

        {tabs.map((tab) => (
          <TabsContent key={tab.value} value={tab.value} className="mt-4">
            {tab.value === "market" && marketTabs && marketTabs.length > 0 ? (
              <Tabs value={activeMarket} onValueChange={onMarketChange}>
                <TabsList>
                  {marketTabs.map((market) => (
                    <TabsTrigger key={market.value} value={market.value}>{market.label}</TabsTrigger>
                  ))}
                </TabsList>
                {marketTabs.map((market) => (
                  <TabsContent key={market.value} value={market.value} className="mt-4">
                    {market.content}
                  </TabsContent>
                ))}
              </Tabs>
            ) : (
              tab.content
            )}
          </TabsContent>
        ))}
      </Tabs>
    </div>
  )
}
