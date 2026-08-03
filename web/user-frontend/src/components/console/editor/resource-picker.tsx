import { Label } from "@/components/ui/label"

type ConfigEntry = Record<string, unknown>

type ResourceItem = {
  id?: string | number
  name?: string
  display_name?: string
  description?: string
  entry?: string
  url?: string
}

function entryId(item: { id?: string | number; name?: string; url?: string; entry?: string }): string {
  return String(item.id || item.name || item.url || item.entry)
}

/**
 * 编辑器 MCP / Skills / Plugins 勾选器。新建编辑器、编辑器配置、详情页配置弹框共用，
 * 避免三处的资源选择逻辑漂移。选中项以 `{ ...item, id }` 形式落进配置数组。
 */
export function EditorResourcePicker({
  label,
  items,
  selected,
  onChange,
}: {
  label: string
  items: ResourceItem[]
  selected: ConfigEntry[]
  onChange: (next: ConfigEntry[]) => void
}) {
  const selectedIds = new Set(selected.map((entry) => entryId(entry)))
  return (
    <div className="grid gap-2">
      <Label>{label}</Label>
      <div className="max-h-36 overflow-auto rounded-md border p-1">
        {items.length === 0 ? (
          <div className="p-2 text-xs text-muted-foreground">暂无可用项</div>
        ) : (
          items.map((item) => {
            const id = entryId(item)
            const checked = selectedIds.has(id)
            return (
              <label key={id} className="flex cursor-pointer items-start gap-2 rounded px-2 py-1.5 text-sm hover:bg-muted">
                <input
                  type="checkbox"
                  checked={checked}
                  onChange={(event) =>
                    onChange(
                      event.target.checked
                        ? [...selected, { ...item, id }]
                        : selected.filter((entry) => entryId(entry) !== id),
                    )
                  }
                />
                <span className="min-w-0">
                  <span className="block truncate">{item.display_name || item.name || item.entry || id}</span>
                  {item.description && <span className="block truncate text-xs text-muted-foreground">{item.description}</span>}
                </span>
              </label>
            )
          })
        )}
      </div>
    </div>
  )
}
