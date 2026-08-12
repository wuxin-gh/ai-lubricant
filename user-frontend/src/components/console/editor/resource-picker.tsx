import { Label } from "@/components/ui/label"
import { Badge } from "@/components/ui/badge"

export type ConfigEntry = Record<string, unknown>
export type ResourceItem = {
  id?: string | number
  name?: string
  display_name?: string
  description?: string
  entry?: string
  url?: string
  __source?: string
}
export type ItemState = "ready" | "loading" | "failed"

function entryId(item: { id?: string | number; name?: string; url?: string; entry?: string }): string {
  return String(item.id || item.name || item.url || item.entry)
}

export function EditorResourcePicker({ label, items, selected, onChange, mapItem, itemState }: {
  label: string
  items: ResourceItem[]
  selected: ConfigEntry[]
  onChange: (next: ConfigEntry[]) => void
  mapItem?: (item: ResourceItem) => ConfigEntry
  /** 市场 manifest 未加载完成/失败时阻止勾选，避免把索引摘要写进 editor config。 */
  itemState?: (item: ResourceItem) => ItemState
}) {
  const selectedIds = new Set(selected.map((entry) => entryId(entry)))
  const local = items.filter((item) => item.__source !== "marketplace")
  const market = items.filter((item) => item.__source === "marketplace")

  const renderItems = (group: ResourceItem[]) => group.map((item) => {
    const id = entryId(item)
    const checked = selectedIds.has(id)
    const state = itemState?.(item) || "ready"
    const disabled = state !== "ready" && !checked
    return (
      <label key={id} className={`flex items-start gap-2 rounded px-2 py-1.5 text-sm ${disabled ? "cursor-not-allowed opacity-60" : "cursor-pointer hover:bg-muted"}`}>
        <input type="checkbox" checked={checked} disabled={disabled} onChange={(event) => {
          if (event.target.checked) {
            try { onChange([...selected, mapItem ? mapItem(item) : { ...item, id }]) }
            catch { return }
          } else onChange(selected.filter((entry) => entryId(entry) !== id))
        }} />
        <span className="min-w-0 flex-1">
          <span className="flex items-center gap-1.5">
            <span className="block truncate">{item.display_name || item.name || item.entry || id}</span>
            {item.__source === "marketplace" && <Badge variant="outline" className="shrink-0 px-1 py-0 text-[10px]">市场</Badge>}
            {state === "loading" && <span className="text-[10px] text-muted-foreground">加载 manifest...</span>}
            {state === "failed" && <span className="text-[10px] text-destructive">manifest 加载失败</span>}
          </span>
          {item.description && <span className="block truncate text-xs text-muted-foreground">{item.description}</span>}
        </span>
      </label>
    )
  })

  return (
    <div className="grid gap-2">
      <Label>{label}</Label>
      <div className="max-h-48 overflow-auto rounded-md border p-1">
        {items.length === 0 ? <div className="p-2 text-xs text-muted-foreground">暂无可用项</div> : (
          <>
            {local.length > 0 && <><div className="px-2 py-1 text-[10px] font-medium uppercase tracking-wide text-muted-foreground">本地可用</div>{renderItems(local)}</>}
            {market.length > 0 && <><div className="mt-1 border-t px-2 py-1 text-[10px] font-medium uppercase tracking-wide text-muted-foreground">GitHub 市场</div>{renderItems(market)}</>}
          </>
        )}
      </div>
    </div>
  )
}
